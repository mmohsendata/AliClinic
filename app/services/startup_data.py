"""Starter ("startup") data for a new business: lab catalogue, pharmacy formulary, lab supplies.

IMPORTANT - this is a *starting point*, not clinical authority:
* Lab reference ranges are common adult values; real ranges depend on the analyser, method and population.
  Seeded tests are therefore NOT approved: ``template_approved`` and ``reference_verified`` are False and the
  system refuses to order / approve them until the lab director reviews each one in the catalogue
  (or ticks "I reviewed" when seeding, which records who approved and when).
* Prices are 0 - every business sets its own. ``unpriced`` counts what still needs a price.
* The formulary lists generic names only (no brands, no licensed database). Stock is empty.

Seeding is idempotent: items that already exist (by code / generic+strength+form / name) are skipped, so it is
safe to run again after upgrades and never overwrites a business's edits.
"""
from uuid import uuid4

from app.core.common import audit, now_iso
from app.services.lab_templates import STARTER_TEMPLATES

# (code, Arabic name, English name, category, sample, unit, reference range)
# Range syntax is the one understood by app/services/ranges.py ("M:"/"F:" per sex, "<x", "a-b", "| crit <x >y").
# Qualitative tests have an empty range and are never flagged automatically.
LAB_TESTS = [
    # كيمياء سريرية
    ("GLU-2PP", "سكر بعد الأكل بساعتين", "2-hour postprandial glucose", "كيمياء سريرية", "مصل/بلازما", "mg/dL", "<140"),
    ("GLU-R", "سكر عشوائي", "Random glucose", "كيمياء سريرية", "مصل/بلازما", "mg/dL", ""),
    ("UREA", "يوريا", "Urea", "كيمياء سريرية", "مصل الدم", "mg/dL", "15-45"),
    ("URIC", "حمض اليوريك", "Uric acid", "كيمياء سريرية", "مصل الدم", "mg/dL", "M: 3.4-7.0; F: 2.4-6.0"),
    ("TP", "البروتين الكلي", "Total protein", "كيمياء سريرية", "مصل الدم", "g/dL", "6.0-8.3"),
    ("ALB", "الألبومين", "Albumin", "كيمياء سريرية", "مصل الدم", "g/dL", "3.4-5.4"),
    ("BIL-T", "بيليروبين كلي", "Total bilirubin", "كيمياء سريرية", "مصل الدم", "mg/dL", "0.1-1.2"),
    ("BIL-D", "بيليروبين مباشر", "Direct bilirubin", "كيمياء سريرية", "مصل الدم", "mg/dL", "0-0.3"),
    ("ALT", "ALT (GPT)", "Alanine aminotransferase", "كيمياء سريرية", "مصل الدم", "U/L", "4-36"),
    ("AST", "AST (GOT)", "Aspartate aminotransferase", "كيمياء سريرية", "مصل الدم", "U/L", "8-33"),
    ("ALP", "الفوسفاتاز القلوي", "Alkaline phosphatase", "كيمياء سريرية", "مصل الدم", "U/L", "20-130"),
    ("GGT", "غاما جي تي", "Gamma-glutamyl transferase", "كيمياء سريرية", "مصل الدم", "U/L", "M: 8-61; F: 5-36"),
    ("AMY", "أميليز", "Amylase", "كيمياء سريرية", "مصل الدم", "U/L", "30-110"),
    ("LIP", "ليبيز", "Lipase", "كيمياء سريرية", "مصل الدم", "U/L", "0-160"),
    ("CK", "كرياتين كيناز", "Creatine kinase", "كيمياء سريرية", "مصل الدم", "U/L", "M: 39-308; F: 26-192"),
    ("CKMB", "CK-MB", "CK-MB", "كيمياء سريرية", "مصل الدم", "U/L", "<25"),
    ("LDH", "لاكتات ديهيدروجينيز", "Lactate dehydrogenase", "كيمياء سريرية", "مصل الدم", "U/L", "140-280"),
    ("TROP-I", "تروبونين I", "Troponin I", "كيمياء سريرية", "مصل الدم", "ng/mL", "<0.04"),
    ("CA", "كالسيوم", "Calcium", "كيمياء سريرية", "مصل الدم", "mg/dL", "8.5-10.2"),
    ("PHOS", "فوسفور", "Phosphorus", "كيمياء سريرية", "مصل الدم", "mg/dL", "2.5-4.5"),
    ("MG", "مغنيسيوم", "Magnesium", "كيمياء سريرية", "مصل الدم", "mg/dL", "1.7-2.2"),
    ("LACT", "لاكتات", "Lactate", "كيمياء سريرية", "بلازما", "mmol/L", "0.5-2.2"),
    ("HCY", "هوموسيستين", "Homocysteine", "كيمياء سريرية", "مصل الدم", "µmol/L", "5-15"),
    ("INS-F", "إنسولين صائم", "Fasting insulin", "كيمياء سريرية", "مصل الدم", "µIU/mL", "2-25"),
    # أمراض الدم والتخثر
    ("FERR", "فيريتين", "Ferritin", "أمراض الدم", "مصل الدم", "ng/mL", "M: 24-336; F: 11-307"),
    ("B12", "فيتامين B12", "Vitamin B12", "أمراض الدم", "مصل الدم", "pg/mL", "200-900"),
    ("FOL", "حمض الفوليك", "Folate", "أمراض الدم", "مصل الدم", "ng/mL", ">4"),
    ("RETIC", "الشبكيات", "Reticulocyte count", "أمراض الدم", "دم كامل EDTA", "%", "0.5-2.5"),
    ("PT", "زمن البروثرومبين", "Prothrombin time", "أمراض الدم", "بلازما سترات", "ثانية", "11-13.5"),
    ("INR", "INR", "INR", "أمراض الدم", "بلازما سترات", "", "0.8-1.2"),
    ("APTT", "زمن الثرومبوبلاستين الجزئي", "aPTT", "أمراض الدم", "بلازما سترات", "ثانية", "25-35"),
    ("DDIM", "دي-دايمر", "D-dimer", "أمراض الدم", "بلازما سترات", "µg/mL FEU", "<0.5"),
    ("ABO", "فصيلة الدم وRh", "Blood group and Rh", "أمراض الدم", "دم كامل EDTA", "", ""),
    # هرمونات
    ("TSH", "TSH", "Thyroid stimulating hormone", "هرمونات", "مصل الدم", "µIU/mL", "0.4-4.0"),
    ("FT4", "الثيروكسين الحر FT4", "Free T4", "هرمونات", "مصل الدم", "ng/dL", "0.8-1.8"),
    ("FT3", "ثلاثي يودوثيرونين الحر FT3", "Free T3", "هرمونات", "مصل الدم", "pg/mL", "2.3-4.2"),
    ("PRL", "برولاكتين", "Prolactin", "هرمونات", "مصل الدم", "ng/mL", "4-23"),
    ("FSH", "FSH", "Follicle stimulating hormone", "هرمونات", "مصل الدم", "mIU/mL", ""),
    ("LH", "LH", "Luteinizing hormone", "هرمونات", "مصل الدم", "mIU/mL", ""),
    ("E2", "إستراديول", "Estradiol", "هرمونات", "مصل الدم", "pg/mL", ""),
    ("TESTO", "تستوستيرون كلي", "Total testosterone", "هرمونات", "مصل الدم", "ng/dL", "M: 300-1000; F: 15-70"),
    ("CORT", "كورتيزول صباحي", "Cortisol (morning)", "هرمونات", "مصل الدم", "µg/dL", "6-23"),
    ("PSA", "PSA", "Prostate specific antigen", "دلالات الأورام", "مصل الدم", "ng/mL", "<4.0"),
    ("BHCG", "هرمون الحمل (كمي)", "Beta-hCG (quantitative)", "هرمونات", "مصل الدم", "mIU/mL", ""),
    # مناعة والتهابات
    ("RF", "العامل الروماتويدي", "Rheumatoid factor", "مناعة", "مصل الدم", "IU/mL", "<14"),
    ("ASO", "ASO", "Anti-streptolysin O", "مناعة", "مصل الدم", "IU/mL", "<200"),
    ("ATPO", "مضاد TPO", "Anti-TPO antibodies", "مناعة", "مصل الدم", "IU/mL", "<35"),
    ("PCT", "بروكالسيتونين", "Procalcitonin", "مناعة", "مصل الدم", "ng/mL", "<0.5"),
    # أمراض معدية (نوعية)
    ("HBSAG", "HBsAg", "Hepatitis B surface antigen", "أمراض معدية", "مصل الدم", "", "غير تفاعلي"),
    ("HCV", "HCV Ab", "Hepatitis C antibody", "أمراض معدية", "مصل الدم", "", "غير تفاعلي"),
    ("HIV", "HIV Ag/Ab", "HIV antigen/antibody", "أمراض معدية", "مصل الدم", "", "غير تفاعلي"),
    ("HPYL-AG", "هيليكوباكتر بايلوري (براز)", "H. pylori stool antigen", "أمراض معدية", "براز", "", "سلبي"),
    ("WIDAL", "فيدال", "Widal test", "أمراض معدية", "مصل الدم", "", ""),
    ("MAL", "فيلم الملاريا", "Malaria blood film", "أمراض معدية", "دم كامل EDTA", "", "سلبي"),
    # براز وبول وزراعات
    ("STOOL", "تحليل براز", "Stool examination", "تحليل البراز", "براز", "", ""),
    ("FOBT", "دم خفي في البراز", "Fecal occult blood", "تحليل البراز", "براز", "", "سلبي"),
    ("UPT", "اختبار حمل بول", "Urine pregnancy test", "تحليل البول", "بول", "", "سلبي"),
    ("UCULT", "مزرعة بول", "Urine culture", "ميكروبيولوجيا", "بول", "", ""),
    ("BCULT", "مزرعة دم", "Blood culture", "ميكروبيولوجيا", "دم", "", ""),
    ("TCULT", "مزرعة مسحة حلق", "Throat swab culture", "ميكروبيولوجيا", "مسحة", "", ""),
]

# Drug classes in app/services/drug_classes.py are matched by generic name, so keep names in plain lowercase English.
# (generic, strength, form, unit, requires_prescription, controlled, reorder_level)
FORMULARY = [
    # مسكنات وخافضات حرارة
    ("Paracetamol", "500 mg", "أقراص", "علبة", False, False, 20),
    ("Paracetamol", "120 mg/5 mL", "شراب", "عبوة", False, False, 10),
    ("Ibuprofen", "400 mg", "أقراص", "علبة", False, False, 15),
    ("Ibuprofen", "100 mg/5 mL", "شراب", "عبوة", False, False, 10),
    ("Diclofenac", "50 mg", "أقراص", "علبة", True, False, 10),
    ("Diclofenac", "75 mg/3 mL", "حقن", "علبة", True, False, 5),
    ("Naproxen", "500 mg", "أقراص", "علبة", True, False, 10),
    ("Aspirin", "100 mg", "أقراص", "علبة", False, False, 15),
    ("Tramadol", "50 mg", "كبسولات", "علبة", True, True, 5),
    # مضادات حيوية
    ("Amoxicillin", "500 mg", "كبسولات", "علبة", True, False, 15),
    ("Amoxicillin", "250 mg/5 mL", "معلق", "عبوة", True, False, 10),
    ("Amoxicillin clavulanate", "1 g", "أقراص", "علبة", True, False, 15),
    ("Amoxicillin clavulanate", "457 mg/5 mL", "معلق", "عبوة", True, False, 10),
    ("Ampicillin", "500 mg", "كبسولات", "علبة", True, False, 5),
    ("Cefixime", "400 mg", "كبسولات", "علبة", True, False, 8),
    ("Cefuroxime", "500 mg", "أقراص", "علبة", True, False, 8),
    ("Cephalexin", "500 mg", "كبسولات", "علبة", True, False, 8),
    ("Ceftriaxone", "1 g", "حقن", "فيال", True, False, 10),
    ("Azithromycin", "500 mg", "أقراص", "علبة", True, False, 10),
    ("Clarithromycin", "500 mg", "أقراص", "علبة", True, False, 5),
    ("Ciprofloxacin", "500 mg", "أقراص", "علبة", True, False, 10),
    ("Levofloxacin", "500 mg", "أقراص", "علبة", True, False, 5),
    ("Metronidazole", "500 mg", "أقراص", "علبة", True, False, 10),
    ("Co-trimoxazole", "480 mg", "أقراص", "علبة", True, False, 8),
    ("Doxycycline", "100 mg", "كبسولات", "علبة", True, False, 8),
    ("Nitrofurantoin", "100 mg", "كبسولات", "علبة", True, False, 5),
    ("Fluconazole", "150 mg", "كبسولات", "علبة", True, False, 5),
    ("Albendazole", "400 mg", "أقراص", "علبة", False, False, 5),
    # جهاز هضمي
    ("Omeprazole", "20 mg", "كبسولات", "علبة", False, False, 15),
    ("Esomeprazole", "40 mg", "أقراص", "علبة", True, False, 10),
    ("Famotidine", "40 mg", "أقراص", "علبة", False, False, 5),
    ("Domperidone", "10 mg", "أقراص", "علبة", False, False, 10),
    ("Metoclopramide", "10 mg", "أقراص", "علبة", True, False, 5),
    ("Ondansetron", "4 mg", "أقراص", "علبة", True, False, 5),
    ("Hyoscine butylbromide", "10 mg", "أقراص", "علبة", False, False, 10),
    ("Loperamide", "2 mg", "كبسولات", "علبة", False, False, 5),
    ("Oral rehydration salts", "", "أكياس", "علبة", False, False, 20),
    ("Lactulose", "10 g/15 mL", "شراب", "عبوة", False, False, 5),
    ("Simethicone", "40 mg", "أقراص", "علبة", False, False, 5),
    ("Aluminium magnesium hydroxide", "", "معلق", "عبوة", False, False, 5),
    # جهاز تنفسي وحساسية
    ("Salbutamol", "100 mcg/dose", "بخاخ", "عبوة", True, False, 8),
    ("Budesonide", "200 mcg/dose", "بخاخ", "عبوة", True, False, 5),
    ("Montelukast", "10 mg", "أقراص", "علبة", True, False, 5),
    ("Cetirizine", "10 mg", "أقراص", "علبة", False, False, 15),
    ("Loratadine", "10 mg", "أقراص", "علبة", False, False, 10),
    ("Chlorpheniramine", "4 mg", "أقراص", "علبة", False, False, 5),
    ("Dextromethorphan", "15 mg/5 mL", "شراب", "عبوة", False, False, 5),
    ("Ambroxol", "30 mg/5 mL", "شراب", "عبوة", False, False, 5),
    ("Prednisolone", "5 mg", "أقراص", "علبة", True, False, 5),
    ("Dexamethasone", "4 mg/mL", "حقن", "علبة", True, False, 5),
    ("Normal saline nasal drops", "0.9%", "قطرة أنف", "عبوة", False, False, 5),
    # قلب وضغط وسكر ودهون
    ("Amlodipine", "5 mg", "أقراص", "علبة", True, False, 10),
    ("Lisinopril", "10 mg", "أقراص", "علبة", True, False, 8),
    ("Enalapril", "10 mg", "أقراص", "علبة", True, False, 5),
    ("Losartan", "50 mg", "أقراص", "علبة", True, False, 10),
    ("Valsartan", "80 mg", "أقراص", "علبة", True, False, 5),
    ("Bisoprolol", "5 mg", "أقراص", "علبة", True, False, 8),
    ("Atenolol", "50 mg", "أقراص", "علبة", True, False, 5),
    ("Hydrochlorothiazide", "25 mg", "أقراص", "علبة", True, False, 5),
    ("Furosemide", "40 mg", "أقراص", "علبة", True, False, 5),
    ("Spironolactone", "25 mg", "أقراص", "علبة", True, False, 5),
    ("Atorvastatin", "20 mg", "أقراص", "علبة", True, False, 10),
    ("Rosuvastatin", "10 mg", "أقراص", "علبة", True, False, 5),
    ("Clopidogrel", "75 mg", "أقراص", "علبة", True, False, 5),
    ("Warfarin", "5 mg", "أقراص", "علبة", True, False, 3),
    ("Isosorbide dinitrate", "10 mg", "أقراص", "علبة", True, False, 3),
    ("Metformin", "500 mg", "أقراص", "علبة", True, False, 15),
    ("Metformin", "1000 mg", "أقراص", "علبة", True, False, 10),
    ("Gliclazide", "60 mg", "أقراص", "علبة", True, False, 8),
    ("Glimepiride", "2 mg", "أقراص", "علبة", True, False, 5),
    ("Sitagliptin", "100 mg", "أقراص", "علبة", True, False, 3),
    ("Insulin regular", "100 IU/mL", "حقن", "فيال", True, False, 5),
    ("Insulin isophane NPH", "100 IU/mL", "حقن", "فيال", True, False, 5),
    ("Levothyroxine", "50 mcg", "أقراص", "علبة", True, False, 5),
    # عصبية ونفسية
    ("Diazepam", "5 mg", "أقراص", "علبة", True, True, 3),
    ("Alprazolam", "0.5 mg", "أقراص", "علبة", True, True, 3),
    ("Clonazepam", "0.5 mg", "أقراص", "علبة", True, True, 3),
    ("Morphine", "10 mg/mL", "حقن", "أمبول", True, True, 3),
    ("Pethidine", "50 mg/mL", "حقن", "أمبول", True, True, 3),
    ("Sertraline", "50 mg", "أقراص", "علبة", True, False, 5),
    ("Escitalopram", "10 mg", "أقراص", "علبة", True, False, 5),
    ("Amitriptyline", "25 mg", "أقراص", "علبة", True, False, 3),
    ("Carbamazepine", "200 mg", "أقراص", "علبة", True, False, 3),
    ("Sodium valproate", "500 mg", "أقراص", "علبة", True, False, 3),
    ("Gabapentin", "300 mg", "كبسولات", "علبة", True, False, 5),
    ("Sumatriptan", "50 mg", "أقراص", "علبة", True, False, 3),
    ("Betahistine", "16 mg", "أقراص", "علبة", True, False, 3),
    # فيتامينات ومعادن
    ("Vitamin D3", "50000 IU", "كبسولات", "علبة", False, False, 10),
    ("Vitamin D3", "1000 IU", "أقراص", "علبة", False, False, 10),
    ("Vitamin B12 (cyanocobalamin)", "1000 mcg/mL", "حقن", "علبة", True, False, 5),
    ("Folic acid", "5 mg", "أقراص", "علبة", False, False, 10),
    ("Ferrous sulfate", "200 mg", "أقراص", "علبة", False, False, 10),
    ("Calcium carbonate", "500 mg", "أقراص", "علبة", False, False, 10),
    ("Multivitamin", "", "أقراص", "علبة", False, False, 10),
    ("Zinc sulfate", "20 mg", "أقراص", "علبة", False, False, 5),
    ("Vitamin C", "500 mg", "أقراص", "علبة", False, False, 10),
    # جلدية وعيون وأذن وموضعية
    ("Hydrocortisone", "1%", "كريم", "أنبوب", False, False, 5),
    ("Betamethasone", "0.1%", "كريم", "أنبوب", True, False, 5),
    ("Clotrimazole", "1%", "كريم", "أنبوب", False, False, 5),
    ("Fusidic acid", "2%", "كريم", "أنبوب", True, False, 5),
    ("Mupirocin", "2%", "مرهم", "أنبوب", True, False, 3),
    ("Povidone iodine", "10%", "محلول", "عبوة", False, False, 10),
    ("Silver sulfadiazine", "1%", "كريم", "أنبوب", True, False, 3),
    ("Permethrin", "5%", "كريم", "أنبوب", False, False, 3),
    ("Chloramphenicol", "0.5%", "قطرة عين", "عبوة", True, False, 5),
    ("Ciprofloxacin", "0.3%", "قطرة عين/أذن", "عبوة", True, False, 5),
    ("Artificial tears carboxymethylcellulose", "0.5%", "قطرة عين", "عبوة", False, False, 10),
    # نسائية وأخرى
    ("Mefenamic acid", "500 mg", "أقراص", "علبة", False, False, 10),
    ("Tranexamic acid", "500 mg", "كبسولات", "علبة", True, False, 5),
    ("Progesterone", "200 mg", "كبسولات", "علبة", True, False, 3),
    ("Sodium chloride", "0.9% 500 mL", "محلول وريدي", "كيس", True, False, 10),
    ("Dextrose", "5% 500 mL", "محلول وريدي", "كيس", True, False, 10),
    ("Adrenaline epinephrine", "1 mg/mL", "حقن", "أمبول", True, False, 5),
]

# Consumables a lab typically tracks. (name, unit, reorder level)
LAB_SUPPLIES = [
    ("أنابيب EDTA (بنفسجي)", "أنبوب", 100), ("أنابيب سيروم (أحمر/ذهبي)", "أنبوب", 100),
    ("أنابيب سترات (أزرق)", "أنبوب", 50), ("أنابيب هيبارين (أخضر)", "أنبوب", 50),
    ("أنابيب فلوريد (رمادي)", "أنبوب", 50), ("إبر سحب الدم", "قطعة", 200), ("حاملات الإبر", "قطعة", 50),
    ("قفازات فحص", "زوج", 200), ("كحول طبي 70%", "لتر", 5), ("قطن", "كيس", 10), ("لصقات جروح", "علبة", 5),
    ("كاسات عينات بول", "قطعة", 100), ("كاسات عينات براز", "قطعة", 100), ("شرائح تحليل بول", "شريط", 5),
    ("شرائح مجهر", "علبة", 5), ("أغطية شرائح", "علبة", 5), ("صبغة ليشمان/جيمزا", "زجاجة", 2),
    ("كواشف كيمياء حيوية (عام)", "علبة", 2), ("كواشف عدّ دم كامل", "علبة", 2), ("معايير ومعايرة (Calibrators)", "علبة", 1),
    ("عينات ضبط الجودة (QC)", "علبة", 1), ("حاويات نفايات حادة", "قطعة", 5),
    ("أكياس نفايات طبية", "كيس", 20), ("اختبار حمل سريع", "شريط", 20),
]

# Doctor/provider specialities offered as suggestions in sign-up and profile forms (free text is still allowed).
SPECIALTIES = [
    "طب عام", "طب أسرة", "باطنة", "أطفال", "نساء وتوليد", "جراحة عامة", "عظام", "قلب وأوعية دموية", "جلدية",
    "أنف وأذن وحنجرة", "عيون", "مسالك بولية", "أعصاب", "نفسية", "غدد صماء وسكر", "جهاز هضمي", "صدرية",
    "كلى", "روماتيزم", "أورام", "أسنان", "تغذية علاجية", "علاج طبيعي", "تخدير", "أشعة", "مختبرات وتحاليل",
    "صيدلة إكلينيكية", "تمريض", "طب طوارئ", "جراحة تجميل", "مخ وأعصاب جراحة", "أوعية دموية جراحة", "أمراض معدية",
]


def _template_test(template):
    return {
        "code": template["code"], "name": template["name"], "english_name": template["english_name"],
        "category": template["category"], "sample_type": template["sample_type"],
        "result_template": [dict(c) for c in template["result_template"]],
        "reference_source_url": template["reference_source_url"],
    }


def _single_test(row):
    code, name, english, category, sample, unit, rng = row
    return {"code": code, "name": name, "english_name": english, "category": category, "sample_type": sample,
            "result_template": [{"id": code.lower().replace("-", "_"), "name": name, "unit": unit, "reference_range": rng}],
            "reference_source_url": ""}


def seed_lab(data, actor, approve=False):
    """Add the starter catalogue and lab supplies. ``approve`` records that a reviewer accepted the ranges."""
    existing_codes = {t["code"] for t in data["tests"]}
    existing_items = {i["name"].casefold() for i in data["inventory_items"]}
    added_tests = added_items = 0
    for spec in [_template_test(t) for t in STARTER_TEMPLATES] + [_single_test(r) for r in LAB_TESTS]:
        if spec["code"] in existing_codes:
            continue
        test = {"id": str(uuid4()), "price": 0.0, "active": True, "reference_range": "", "inventory_recipe": [],
                "reference_verified": False, "template_approved": False, **spec}
        if approve:
            test.update(reference_verified=True, template_approved=True, reference_verified_by=actor["id"],
                        reference_verified_at=now_iso(), template_approved_by=actor["id"], template_approved_at=now_iso())
        data["tests"].append(test)
        existing_codes.add(spec["code"])
        added_tests += 1
    for name, unit, reorder in LAB_SUPPLIES:
        if name.casefold() in existing_items:
            continue
        data["inventory_items"].append({"id": str(uuid4()), "name": name, "unit": unit, "reorder_level": float(reorder),
                                        "created_at": now_iso()})
        added_items += 1
    audit(data, actor, "startup.lab_seeded", f"{added_tests}+{added_items}")
    return {"tests": added_tests, "supplies": added_items}


def seed_pharmacy(data, actor):
    """Add the starter formulary (no stock, price 0)."""
    known = {(d["generic_name"].casefold(), d["strength"].casefold(), d["form"].casefold()) for d in data["drugs"]}
    skus = {d["sku"] for d in data["drugs"]}
    added = 0
    for index, (generic, strength, form, unit, rx, controlled, reorder) in enumerate(FORMULARY, 1):
        key = (generic.casefold(), strength.casefold(), form.casefold())
        if key in known:
            continue
        sku = f"STD-{index:03d}"
        while sku in skus:
            sku += "x"
        skus.add(sku)
        known.add(key)
        data["drugs"].append({
            "id": str(uuid4()), "sku": sku, "barcode": "", "generic_name": generic, "brand_name": "", "strength": strength,
            "form": form, "unit": unit, "price": 0.0, "reorder_level": float(reorder), "controlled": controlled,
            "requires_prescription": rx or controlled, "active": True, "created_at": now_iso()})
        added += 1
    audit(data, actor, "startup.pharmacy_seeded", str(added))
    return {"drugs": added}


def seed_startup(store, actor, modules, approve_lab=False):
    """Seed the requested modules ('lab', 'clinic', 'pharmacy') atomically; returns counts and what needs attention."""
    wanted = set(modules)

    def op(data):
        out = {}
        if "lab" in wanted:
            out.update(seed_lab(data, actor, approve_lab))
        if "pharmacy" in wanted:
            out.update(seed_pharmacy(data, actor))
        return out
    result = store.update(op)
    data = store.read()
    result["unpriced_tests"] = sum(1 for t in data["tests"] if not t["price"])
    result["unpriced_drugs"] = sum(1 for d in data["drugs"] if not d["price"])
    result["unapproved_tests"] = sum(1 for t in data["tests"] if t["result_template"] and not t.get("template_approved"))
    return result
