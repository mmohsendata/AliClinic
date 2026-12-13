"""Starter drug-class map for allergy screening.

This is a *starter* list (common generics only) so that e.g. an "amoxicillin" prescription is
caught for a patient recorded as allergic to "penicillin". It is not a licensed drug database:
it knows nothing about brand names, combinations beyond those listed, or interactions. The
pharmacist/clinic must review and extend it (edit this file or replace it with a licensed source).
"""

CLASSES = {
    "penicillins": {"penicillin", "amoxicillin", "ampicillin", "piperacillin", "flucloxacillin", "cloxacillin",
                    "dicloxacillin", "oxacillin", "benzylpenicillin", "phenoxymethylpenicillin", "amoxicillin clavulanate",
                    "co-amoxiclav", "augmentin"},
    "cephalosporins": {"cefixime", "ceftriaxone", "cefuroxime", "cefalexin", "cephalexin", "cefaclor", "cefdinir",
                       "cefotaxime", "ceftazidime", "cefepime", "cefazolin", "cefadroxil", "cefpodoxime"},
    "sulfonamides": {"sulfamethoxazole", "sulfadiazine", "sulfasalazine", "co-trimoxazole", "cotrimoxazole",
                     "trimethoprim sulfamethoxazole", "bactrim"},
    "nsaids": {"ibuprofen", "diclofenac", "naproxen", "ketoprofen", "indomethacin", "piroxicam", "meloxicam",
               "celecoxib", "aspirin", "acetylsalicylic acid", "ketorolac", "mefenamic acid", "etoricoxib"},
    "macrolides": {"azithromycin", "clarithromycin", "erythromycin"},
    "fluoroquinolones": {"ciprofloxacin", "levofloxacin", "ofloxacin", "moxifloxacin", "norfloxacin"},
    "opioids": {"morphine", "codeine", "tramadol", "fentanyl", "oxycodone", "pethidine"},
}

ALIASES = {
    "penicillins": {"penicillin", "penicillins", "بنسلين", "البنسلين", "بنسلينات"},
    "cephalosporins": {"cephalosporin", "cephalosporins", "سيفالوسبورين"},
    "sulfonamides": {"sulfa", "sulfonamide", "sulfonamides", "سلفا", "سلفوناميد"},
    "nsaids": {"nsaid", "nsaids", "مضادات الالتهاب غير الستيرويدية", "اسبرين", "أسبرين"},
    "macrolides": {"macrolide", "macrolides", "ماكروليد"},
    "fluoroquinolones": {"quinolone", "quinolones", "fluoroquinolone", "fluoroquinolones", "كينولون"},
    "opioids": {"opioid", "opioids", "opiate", "opiates", "مسكنات أفيونية"},
}

# Documented partial cross-reactivity (low rate, but worth a pharmacist's decision).
CROSS = {"penicillins": {"cephalosporins"}, "cephalosporins": {"penicillins"}}


def _norm(text):
    return " ".join((text or "").casefold().replace("/", " ").replace("+", " ").replace("-", " ").split())


def classes_of(drug_name):
    name = _norm(drug_name)
    return {c for c, members in CLASSES.items()
            if any(m.replace("-", " ") == name or m.replace("-", " ") in name.split() or name.startswith(m.replace("-", " "))
                   for m in members)}


def allergy_classes(allergy):
    a = _norm(allergy)
    found = {c for c, aliases in ALIASES.items() if a in {_norm(x) for x in aliases}}
    return found | classes_of(allergy)
