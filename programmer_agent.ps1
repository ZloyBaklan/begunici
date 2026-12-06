param(
    [int]$Port = 8766,
    [string[]]$AllowedOrigins = @(
        'http://localhost:8000', 'http://127.0.0.1:8000',
        'http://localhost:8015', 'http://127.0.0.1:8015'
    )
)

$ErrorActionPreference = 'Stop'
$readerId = 'C51-EM4095-EM4305-Reader'
$session = $null
$wordAddresses = 5, 6, 7, 8
$listener = [Net.HttpListener]::new()
$listener.Prefixes.Add("http://127.0.0.1:$Port/")

function Send-Json($Response, [int]$Status, $Body) {
    $payload = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $Body -Depth 5 -Compress))
    $Response.StatusCode = $Status
    $Response.ContentType = 'application/json; charset=utf-8'
    $Response.ContentLength64 = $payload.Length
    $Response.OutputStream.Write($payload, 0, $payload.Length)
}

function Invoke-C51([IO.Ports.SerialPort]$Serial, [int]$Group, [int]$Command, [byte[]]$Parameters = @()) {
    $body = [byte[]](@($Group, $Command) + @($Parameters))
    $checksum = 0
    foreach ($octet in $body) { $checksum = $checksum -bxor $octet }

    $packet = [Collections.Generic.List[byte]]::new()
    $packet.AddRange([byte[]]@(0xaa, 0xdd))
    foreach ($octet in [byte[]](@(0, ($body.Length + 1)) + @($body) + @($checksum))) {
        $packet.Add($octet)
        if ($octet -eq 0xaa) { $packet.Add(0) }
    }
    $Serial.DiscardInBuffer()
    $Serial.Write($packet.ToArray(), 0, $packet.Count)

    $clock = [Diagnostics.Stopwatch]::StartNew()
    $frame = [Collections.Generic.List[byte]]::new()
    $started = 0
    $expected = 0
    $escaped = $false
    while ($clock.ElapsedMilliseconds -lt 900) {
        try { $octet = $Serial.ReadByte() } catch [TimeoutException] { continue }

        if ($started -lt 2) {
            if ($started -eq 1 -and $octet -eq 0xdd) { $started = 2 }
            elseif ($octet -eq 0xaa) { $started = 1 }
            else { $started = 0 }
            continue
        }
        if ($escaped) {
            if ($octet -ne 0) { throw 'Invalid C51 response escape.' }
            $octet = 0xaa
            $escaped = $false
        } elseif ($octet -eq 0xaa) {
            $escaped = $true
            continue
        }

        $frame.Add([byte]$octet)
        if ($frame.Count -eq 2) {
            $expected = $frame[0] * 256 + $frame[1] + 2
            if ($expected -lt 6 -or $expected -gt 66) { throw 'Invalid C51 response length.' }
        }
        if ($frame.Count -eq $expected) {
            $xor = 0
            for ($index = 2; $index -lt $expected; $index++) { $xor = $xor -bxor $frame[$index] }
            if ($xor -ne 0 -or $frame[2] -ne $Group -or $frame[3] -ne $Command) {
                throw 'Invalid C51 response.'
            }
            return @{ status = [int]$frame[4]; data = [int[]]$frame.GetRange(5, ($expected - 6)).ToArray() }
        }
    }
    throw [TimeoutException]::new('C51 response timeout.')
}

function Open-C51([string]$Name) {
    $serial = [IO.Ports.SerialPort]::new($Name, 38400, [IO.Ports.Parity]::None, 8, [IO.Ports.StopBits]::One)
    $serial.ReadTimeout = 85
    $serial.WriteTimeout = 900
    try {
        $serial.Open()
        $serial.DtrEnable = $true
        $serial.RtsEnable = $true
        Start-Sleep -Milliseconds 500
        $identity = Invoke-C51 $serial 1 2
        if ($identity.status -ne 0 -or [Text.Encoding]::ASCII.GetString([byte[]]$identity.data) -ne $readerId) {
            throw 'Unexpected C51 identity.'
        }
        return $serial
    } catch {
        $serial.Dispose()
        throw
    }
}

function Close-C51Session {
    if ($null -eq $script:session) { return }
    $serial = $script:session.Serial
    try {
        try { $null = Invoke-C51 $serial 3 6 @(0) } catch {}
        try { $null = Invoke-C51 $serial 1 4 @(1) } catch {}
    } finally {
        $serial.Dispose()
        $script:session = $null
    }
}

function Test-C51Command($Request) {
    $values = @($Request.group, $Request.command) + @($Request.parameters)
    foreach ($value in $values) {
        if (($value -isnot [int] -and $value -isnot [long]) -or $value -lt 0 -or $value -gt 255) {
            return $false
        }
    }
    $argumentCount = $values.Length - 2
    $first = if ($argumentCount) { $values[2] }
    $key = "$($Request.group):$($Request.command)"
    switch ($key) {
        '1:2' { return $argumentCount -eq 0 }
        '1:3' { return $argumentCount -eq 1 -and $first -eq 20 }
        '1:4' { return $argumentCount -eq 1 -and $first -in @(0, 1, 2) }
        '1:11' { return $argumentCount -eq 0 }
        '3:1' { return $argumentCount -eq 5 -and $first -in $wordAddresses }
        '3:2' { return $argumentCount -eq 1 -and ($first -in $wordAddresses -or $first -in @(0, 1, 4, 14, 15)) }
        '3:6' { return $argumentCount -eq 1 -and $first -in @(0, 2) }
        default { return $false }
    }
}

function Handle-Request($Context) {
    $request = $Context.Request
    $response = $Context.Response
    $origin = $request.Headers['Origin']
    if ($origin -cnotin $AllowedOrigins) {
        Send-Json $response 403 @{ error = 'Origin is not allowed.' }
        return
    }

    $response.Headers['Access-Control-Allow-Origin'] = $origin
    $response.Headers['Vary'] = 'Origin'
    if ($request.HttpMethod -eq 'OPTIONS') {
        $response.Headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        $response.Headers['Access-Control-Allow-Headers'] = 'Content-Type'
        if ($request.Headers['Access-Control-Request-Private-Network'] -eq 'true') {
            $response.Headers['Access-Control-Allow-Private-Network'] = 'true'
        }
        $response.StatusCode = 204
        return
    }

    if ($request.HttpMethod -ne 'POST' -or $request.ContentType -notmatch '^application/json(?:;|$)' -or
        $request.ContentLength64 -le 0 -or $request.ContentLength64 -gt 1024) {
        Send-Json $response 400 @{ error = 'Expected a JSON request.' }
        return
    }

    $bodyReader = [IO.StreamReader]::new($request.InputStream, [Text.Encoding]::UTF8)
    try { $body = ConvertFrom-Json -InputObject $bodyReader.ReadToEnd() }
    catch {
        Send-Json $response 400 @{ error = 'Invalid JSON.' }
        return
    } finally { $bodyReader.Dispose() }

    $action = $request.Url.AbsolutePath
    if ($action -in @('/ports', '/open')) {
        if ($null -ne $script:session) {
            Send-Json $response 409 @{ error = 'Программатор уже работает в другой вкладке. Дождитесь окончания операции.' }
            return
        }
        $availablePorts = @([IO.Ports.SerialPort]::GetPortNames() | Sort-Object)
        $name = $body.port
        if ($name) {
            if ($name -isnot [string] -or $name -notmatch '^COM[1-9][0-9]{0,3}$' -or $name -notin $availablePorts) {
                Send-Json $response 404 @{ error = 'Указанный COM-порт не найден в Windows.' }
                return
            }
            $availablePorts = @($name.ToUpperInvariant())
        }

        if ($action -eq '/ports') {
            $found = foreach ($candidate in $availablePorts) {
                try { $probe = Open-C51 $candidate } catch { continue }
                try { $candidate } finally { $probe.Dispose() }
            }
            Send-Json $response 200 @{ ports = @($found | Where-Object { $_ }) }
            return
        }

        if (-not $name) {
            Send-Json $response 400 @{ error = 'Укажите COM-порт программатора.' }
            return
        }
        try { $serial = Open-C51 $availablePorts[0] } catch {
            Send-Json $response 409 @{ error = "Не удалось открыть $name и подтвердить модель C51. Проверьте подключение и доступность порта." }
            return
        }
        $script:session = @{
            Serial = $serial
            Token = [Guid]::NewGuid().ToString('N')
            LastActivity = [DateTime]::UtcNow
        }
        Send-Json $response 200 @{ session = $script:session.Token }
        return
    }

    if ($action -notin @('/command', '/close')) {
        Send-Json $response 404 @{ error = 'Unknown endpoint.' }
        return
    }
    if ($null -eq $script:session -or $body.session -isnot [string] -or $body.session -cne $script:session.Token) {
        Send-Json $response 409 @{ error = 'Сеанс программатора завершён. Повторите операцию.' }
        return
    }
    if ($action -eq '/close') {
        Close-C51Session
        Send-Json $response 200 @{ ok = $true }
        return
    }
    if (-not (Test-C51Command $body)) {
        Send-Json $response 400 @{ error = 'Недопустимая команда программатора.' }
        return
    }

    $script:session.LastActivity = [DateTime]::UtcNow
    try {
        $reply = Invoke-C51 $script:session.Serial $body.group $body.command ([byte[]]$body.parameters)
        Send-Json $response 200 $reply
    } catch {
        Send-Json $response 502 @{ error = 'Программатор не подтвердил команду. Проверьте USB-подключение.' }
    }
}

try {
    $listener.Start()
    Write-Output "C51 programmer bridge: http://127.0.0.1:$Port/"
    $pending = $listener.GetContextAsync()
    while ($listener.IsListening) {
        if ($null -ne $session -and ([DateTime]::UtcNow - $session.LastActivity).TotalSeconds -ge 30) {
            Close-C51Session
        }
        if (-not $pending.Wait(250)) { continue }
        $context = $pending.GetAwaiter().GetResult()
        try {
            Handle-Request $context
        } catch {
            try { Send-Json $context.Response 500 @{ error = 'Ошибка локального моста программатора.' } } catch {}
        } finally {
            $context.Response.Close()
        }
        $pending = $listener.GetContextAsync()
    }
} finally {
    Close-C51Session
    $listener.Close()
}
