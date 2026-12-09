document.querySelectorAll("[data-one-c-autosubmit]").forEach((input) => {
    input.addEventListener("change", () => {
        if (input.dataset.oneCAutosubmit === "operation") {
            input.form.addEventListener("formdata", ({formData}) => {
                for (const name of ["q", "source"]) formData.delete(name);
            }, {once: true});
        }
        input.form.requestSubmit();
    });
});

const download = document.querySelector("[data-one-c-download]");
if (download) {
    const url = new URL(location.href);
    url.searchParams.delete("download");
    history.replaceState(history.state, "", url);
    download.click();
}
