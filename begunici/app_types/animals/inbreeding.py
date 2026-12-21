"""Pedigree kinship of two parents is the inbreeding coefficient of their offspring."""

from dataclasses import dataclass
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter

from .genealogy_export import build_parent_lookup, load_animal_catalog


@dataclass(frozen=True)
class Inbreeding:
    fraction: Fraction | None = None
    ancestors: tuple[str, ...] = ()
    invalid: bool = False

    @property
    def display(self):
        if self.invalid:
            return "Проверьте родословную"
        if self.fraction is None:
            return "-"
        if not self.fraction:
            return "Не выявлено"
        value = f"{float(self.fraction * 100):.6f}".rstrip("0").rstrip(".")
        return value.replace(".", ",") + "%" if value != "0" else "<0,000001%"


class Pedigree:
    """One snapshot per request, including archived parents and unregistered tags."""

    def __init__(self, catalog):
        self.animals, self.folded = build_parent_lookup(catalog)
        self.parents = {}
        self._memo = {}
        graph = TopologicalSorter()
        for tag, animal in self.animals.items():
            mother = self.resolve(animal["mother"])
            father = self.resolve(animal["father"])
            self.parents[tag] = (mother, father)
            graph.add(tag, *(p for p in (mother, father) if p))
            if mother and mother == father:
                # The same animal cannot be both parents. Exclude its descendants too.
                graph.add(tag, tag)

        # A bad loop in one family must not disable checks for the rest of the flock.
        try:
            graph.prepare()
        except CycleError:
            pass
        self.rank = {}
        while graph.is_active():
            ready = graph.get_ready()
            for tag in ready:
                self.rank[tag] = len(self.rank)
            graph.done(*ready)

    @classmethod
    def load(cls):
        return cls(load_animal_catalog(include_archived=True))

    def resolve(self, tag):
        tag = (tag or "").strip()
        if not tag or tag in {"-", "—"}:
            return None
        if tag in self.animals:
            return tag
        # Do not silently link ambiguous spellings. Unknown text-only parents
        # can still be shared ancestors when their tags match exactly.
        key = tag.casefold()
        if key not in self.folded:
            return tag
        row = self.folded[key]
        return row["tag__tag_number"] if row else None

    def _key(self, a, b):
        return (a, b) if self.rank[a] >= self.rank[b] else (b, a)

    def _kinship(self, a, b):
        # Expand the younger of two nodes first. This accounts for every valid
        # pedigree path, without counting ancestors above a shared parent twice.
        root = self._key(a, b)
        pending = [root]
        while pending:
            pair = pending[-1]
            x, y = pair
            if pair in self._memo:
                pending.pop()
                continue
            mother, father = self.parents.get(x, (None, None))
            if x == y:
                # K(x, x) = (1 + F(x)) / 2. Unrecorded founders have F = 0.
                deps = [self._key(mother, father)] if mother and father else []
            else:
                # K(x, y) = (K(mother, y) + K(father, y)) / 2.
                deps = [self._key(p, y) for p in (mother, father) if p]
            missing = [key for key in deps if key not in self._memo]
            if missing:
                pending.extend(missing)
                continue
            terms = [self._memo[key] for key in deps]
            total = sum((value for value, _ in terms), Fraction(int(x == y)))
            common = frozenset({x}) if x == y else frozenset().union(*(s for _, s in terms))
            self._memo[pair] = total / 2, common
            pending.pop()
        return self._memo[root]

    def offspring(self, father, mother):
        father, mother = self.resolve(father), self.resolve(mother)
        if not father or not mother:
            return Inbreeding()
        if father == mother or any(t in self.animals and t not in self.rank for t in (father, mother)):
            return Inbreeding(invalid=True)
        if father not in self.rank or mother not in self.rank:
            return Inbreeding()
        fraction, common = self._kinship(father, mother)
        if not fraction and not all(any(self.parents.get(tag, ())) for tag in (father, mother)):
            return Inbreeding()
        return Inbreeding(fraction, tuple(sorted(common)))


def animal_inbreeding(animal):
    if not animal.father or not animal.mother:
        return Inbreeding()
    return Pedigree.load().offspring(animal.father, animal.mother)
