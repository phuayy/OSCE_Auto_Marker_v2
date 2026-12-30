"""Clinical words a transcript clean-up takes as said, never as a misrecognition.

A transcript word that spells one of these is a real medicine the speaker named.
``transcript_correction`` never rewrites it into a different corpus term: turning
"quinine" into the corpus's "quinidine", or "amoxicillin" into "ampicillin",
would hand the scorers a drug the student never said.

Generic names only (INN, with the British and US spellings a clinician may use),
one lowercase token each: a combination product by its co-name ("co-amoxiclav"),
an "X acid" by its first word ("tranexamic"). Ordinary English words are left
out on purpose. They are what a transcriber breaks a clinical term into ("para
set a mole", "nasal blog"), so protecting them would switch the corrector off.

``CLINICAL_TERMS`` is the same protection for the non-medicine words a corpus
cannot list the look-alikes of: a correct "hypoglycaemia" is 0.89 similar to a
corpus "hyperglycaemia" and would otherwise be rewritten into the opposite
finding. Only real, easily confused terms (both members of each pair, UK and US
spelling) belong there, never a misspelling. The shipped corpora's own
look-alikes are among them: a student's "palpitations" is not the seeded
"palpation", nor "antipyretics" its "antibiotics", so a term added to
``SEED_CORPORA`` brings the clinical words it could swallow with it.
``COMMON_WORDS`` lists the few ordinary words a seeded term would swallow
whole. ``PROTECTED_WORDS`` is what the corrector reads, through
``protected_stem``: a word is protected in every form it is said in, so the
adjective "hypoglycaemic", the possessive "quinine's" and the hyphenated
"hypo-glycaemia" are as safe as the words themselves. The optional LLM clean-up
(``llm_preprocess``) is held to the first two lists through ``stated_terms``.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator

MEDICINE_NAMES: frozenset[str] = frozenset(
    """
    abacavir abatacept acamprosate acarbose acebutolol aceclofenac acetaminophen
    acetazolamide acetylcysteine aciclovir aclidinium acrivastine acyclovir adalimumab
    adapalene adefovir adenosine adrenaline agomelatine albendazole albuterol
    alendronate alendronic alfacalcidol alfentanil alfuzosin alirocumab allopurinol
    almotriptan alogliptin alprazolam alteplase amantadine amethocaine amikacin
    amiloride aminophylline amiodarone amisulpride amitriptyline amlodipine amoxicillin
    amoxycillin amphotericin ampicillin anakinra anastrozole anidulafungin apixaban
    aprepitant aripiprazole artemether artesunate asenapine aspirin atazanavir atenolol
    atomoxetine atorvastatin atosiban atovaquone atracurium atropine avibactam
    azathioprine azilsartan azithromycin aztreonam bacitracin baclofen balsalazide
    beclometasone beclomethasone benazepril bendrofluazide bendroflumethiazide
    benralizumab benserazide benzocaine benzylpenicillin betahistine betamethasone
    bevacizumab bezafibrate bictegravir bilastine bisacodyl bisoprolol bleomycin
    bortezomib brivaracetam bromocriptine budesonide bumetanide bupivacaine
    buprenorphine bupropion buspirone cabergoline calcipotriol calcitriol canagliflozin
    candesartan capecitabine captopril carbamazepine carbidopa carbimazole carbocisteine
    carboplatin carboprost cariprazine carvedilol caspofungin cefaclor cefadroxil
    cefalexin cefazolin cefepime cefiderocol cefixime cefotaxime cefoxitin cefpodoxime
    ceftaroline ceftazidime ceftolozane ceftriaxone cefuroxime celecoxib cephalexin
    certolizumab cetirizine chloramphenicol chlordiazepoxide chlorhexidine chloroquine
    chlorphenamine chlorpheniramine chlorpromazine chlortalidone chlorthalidone
    cholecalciferol cholestyramine ciclesonide ciclosporin cilastatin cimetidine
    cinnarizine ciprofloxacin cisatracurium cisplatin citalopram clarithromycin
    clavulanate clindamycin clobazam clomifene clomiphene clomipramine clonazepam
    clonidine clopidogrel clotrimazole cloxacillin clozapine co-amoxiclav co-beneldopa
    co-careldopa co-codamol co-dydramol co-trimoxazole codeine colchicine colecalciferol
    colestyramine colistin cortisone cyanocobalamin cyclizine cyclopentolate
    cyclophosphamide cyclosporine cyproterone cytarabine dabigatran dalteparin
    dantrolene dapagliflozin dapsone daptomycin darifenacin darunavir deflazacort
    demeclocycline denosumab desflurane desloratadine desmopressin desogestrel
    desvenlafaxine dexamethasone dexamfetamine dexketoprofen dextromethorphan
    diamorphine diazepam diclofenac dicloxacillin dienogest digoxin dihydrocodeine
    diltiazem diphenhydramine dipyridamole disulfiram dobutamine docetaxel docusate
    dolutegravir domperidone donepezil dopamine dosulepin dothiepin doxazosin doxepin
    doxorubicin doxycycline dronedarone drospirenone dulaglutide duloxetine dupilumab
    dutasteride econazole edoxaban efavirenz eletriptan empagliflozin emtricitabine
    enalapril enoxaparin entacapone entecavir ephedrine epinephrine epirubicin
    eplerenone eprosartan ergocalciferol ergometrine ertapenem ertugliflozin
    erythromycin escitalopram eslicarbazepine esmolol esomeprazole estradiol etanercept
    ethambutol ethinylestradiol ethosuximide etodolac etomidate etonogestrel etoposide
    etoricoxib everolimus evolocumab exemestane exenatide ezetimibe famciclovir
    famotidine febuxostat felodipine fenofibrate fentanyl fesoterodine fexofenadine
    fidaxomicin finasteride flecainide flucloxacillin fluconazole flucytosine
    fludrocortisone flumazenil fluorouracil fluoxetine flupentixol flurbiprofen
    fluticasone fluvastatin fluvoxamine fondaparinux formoterol fosfomycin fosinopril
    fosphenytoin frovatriptan frusemide furosemide fusidic gabapentin galantamine
    ganciclovir gemcitabine gemfibrozil gentamicin glibenclamide gliclazide glimepiride
    glipizide glucagon glyburide glycopyrrolate glycopyrronium golimumab granisetron
    griseofulvin guaifenesin guanfacine haloperidol heparin hydralazine
    hydrochlorothiazide hydrocodone hydrocortisone hydromorphone hydroxocobalamin
    hydroxycarbamide hydroxychloroquine hydroxyurea hydroxyzine hyoscine ibandronate
    ibuprofen idarucizumab imatinib imidapril imipenem imipramine inclisiran indacaterol
    indapamide indometacin indomethacin infliximab insulin ipratropium irbesartan
    isavuconazole isoflurane isoniazid isoprenaline isosorbide isotretinoin itraconazole
    ivabradine ivermectin kanamycin ketamine ketoconazole ketoprofen ketorolac labetalol
    lacosamide lactulose lamivudine lamotrigine lanreotide lansoprazole latanoprost
    ledipasvir leflunomide lenalidomide lercanidipine letrozole levetiracetam
    levobupivacaine levocetirizine levodopa levofloxacin levomepromazine levonorgestrel
    levosimendan levothyroxine lidocaine lignocaine linagliptin lincomycin linezolid
    liothyronine liraglutide lisdexamfetamine lisinopril lithium lixisenatide
    lofepramine loperamide lopinavir loratadine lorazepam losartan lovastatin
    lumefantrine lurasidone lymecycline macrogol mannitol mebendazole mebeverine
    mecillinam medroxyprogesterone mefenamic mefloquine melatonin meloxicam memantine
    meperidine mepolizumab mercaptopurine meropenem mesalamine mesalazine metaraminol
    metformin methadone methenamine methimazole methotrexate methyldopa methylphenidate
    methylprednisolone metoclopramide metolazone metoprolol metronidazole micafungin
    miconazole midazolam mifepristone milrinone minocycline minoxidil mirabegron
    mirtazapine misoprostol moclobemide modafinil molnupiravir mometasone montelukast
    morphine moxifloxacin moxonidine mupirocin mycophenolate nabumetone nadolol
    nafcillin nalbuphine naloxone naltrexone naproxen naratriptan nateglinide nebivolol
    nefopam neomycin neostigmine nevirapine nicardipine nicorandil nifedipine nimodipine
    nirmatrelvir nitrazepam nitrofurantoin nitroglycerin nivolumab nizatidine
    noradrenaline norepinephrine norethisterone norfloxacin nortriptyline nystatin
    octreotide oestradiol ofloxacin olanzapine olmesartan olodaterol olsalazine
    omalizumab omeprazole ondansetron ornidazole oseltamivir oxacillin oxaliplatin
    oxazepam oxcarbazepine oxybutynin oxycodone oxytetracycline oxytocin paclitaxel
    paliperidone pancreatin pantoprazole paracetamol paroxetine pembrolizumab penicillin
    pentazocine perindopril permethrin pethidine phenelzine phenobarbital phenobarbitone
    phenoxymethylpenicillin phenylephrine phenytoin pholcodine phytomenadione
    picosulfate pilocarpine pindolol pioglitazone piperacillin piroxicam pitavastatin
    pivmecillinam pizotifen polymyxin posaconazole povidone pramipexole prasugrel
    pravastatin praziquantel prazosin prednisolone prednisone pregabalin prilocaine
    primaquine primidone probenecid procaine prochlorperazine progesterone proguanil
    promethazine propafenone propofol propranolol propylthiouracil protamine
    pseudoephedrine pyrantel pyrazinamide pyridostigmine pyridoxine quetiapine quinapril quinidine quinine
    rabeprazole raloxifene raltegravir ramipril ranitidine ranolazine rasagiline
    remdesivir remifentanil repaglinide ribavirin riboflavin rifabutin rifampicin
    rifampin rifaximin rilpivirine riluzole risedronate risperidone ritonavir rituximab
    rivaroxaban rivastigmine rizatriptan rocuronium roflumilast ropinirole ropivacaine
    rosiglitazone rosuvastatin rotigotine roxithromycin rupatadine sacubitril salbutamol
    salmeterol saxagliptin secukinumab selegiline semaglutide senna sertraline
    sevoflurane sildenafil silodosin simethicone simeticone simvastatin sirolimus
    sitagliptin sofosbuvir solifenacin somatropin sotalol spironolactone streptokinase
    streptomycin succinylcholine sucralfate sufentanil sugammadex sulfadiazine
    sulfamethoxazole sulfasalazine sulphasalazine sulpiride sumatriptan suxamethonium
    tacrolimus tadalafil tamoxifen tamsulosin tapentadol tazobactam tedizolid
    teicoplanin telmisartan temazepam temocillin tenecteplase tenofovir terazosin
    terbinafine terbutaline teriparatide terlipressin testosterone tetracaine
    tetracycline thalidomide theophylline thiamazole thiamine thiopental thyroxine
    ticagrelor ticarcillin tigecycline timolol tinidazole tinzaparin tiotropium
    tirzepatide tizanidine tobramycin tocilizumab tolbutamide tolterodine topiramate
    torasemide torsemide tramadol trandolapril tranexamic tranylcypromine trastuzumab
    trazodone tretinoin triamcinolone triamterene trimethoprim tropicamide trospium
    ulipristal umeclidinium ursodeoxycholic ustekinumab valaciclovir valacyclovir
    valganciclovir valproate valsartan vancomycin vardenafil varenicline vasopressin
    vecuronium vedolizumab velpatasvir venlafaxine verapamil vilanterol vildagliptin
    vinblastine vincristine voriconazole vortioxetine warfarin zafirlukast zanamivir
    zidovudine ziprasidone zoledronate zoledronic zolmitriptan zolpidem zonisamide
    zopiclone zuclopenthixol
    """.split()
)

CLINICAL_TERMS: frozenset[str] = frozenset(
    """
    anaemia anemia antibiotic antibiotics antipyretic antipyretics antiseptic antiseptics
    aphagia aphasia aphonia appendicitis apraxia auscultation bradycardia
    bradypnea bradypnoea bronchiolitis bronchitis carcinoma catalepsy cataract
    colitis cystitis diarrhea diarrhoea diplegia diplopia dysentery dyspepsia
    dysphagia dysphasia dysphonia dysplasia dyspnea dyspnoea dyspraxia dysuria
    earache earaches enteritis epilepsy fasciculation fasciculations gastritis
    gastroenteritis glaucoma headache headaches hemiplegia hypercalcaemia
    hypercalcemia hyperglycaemia hyperglycemia hyperkalaemia hyperkalemia
    hypernatraemia hypernatremia hyperoxia hypertension hyperthermia hyperthyroidism
    hypertonia hyperventilation hypocalcaemia hypocalcemia hypoglycaemia
    hypoglycemia hypokalaemia hypokalemia hyponatraemia hyponatremia hypotension
    hypothermia hypothyroidism hypotonia hypoventilation hypoxaemia hypoxemia
    hypoxia ileum ilium ischaemia ischemia laryngitis lymphoma melanoma narcolepsy
    nephritis osteoarthritis osteomyelitis osteopenia osteoporosis palpation
    palpitation palpitations pancreatitis
    paraplegia pericardial pericarditis perineal perineum peritoneal peritonitis
    peroneal pharyngitis pleural
    pleuritis pyelonephritis quadriplegia sarcoma septicaemia septicemia tachycardia
    tachypnea tachypnoea tonsillitis ureter urethra urethritis
    """.split()
)

COMMON_WORDS: frozenset[str] = frozenset(
    """
    antibodies bulletins chancing closings commonwealth communicate conclude
    constant defects disordered escalation estimation estimations hartford
    inflation inflations influence influenced influential initiations
    investigate investigated investigating investigative investigator
    investigators invitations listings litigation litigations longest lounges
    mitigation mitigations navigation navigations needing parkinson perfusion
    permission persuasion placings priestly progression purchasing rants rents
    reunions scientists secretariat seeding seeing seeking seeming seizing
    sensing sensitives sequencing silencing sinisters socialist solicitor
    squeezing sunsets syncing
    """.split()
)
"""Ordinary English words a shipped corpus term would swallow whole.

The rule above still holds: an ordinary word a transcriber breaks a term into
("set", "mole", "blog") is never listed. These are whole words that stand alone
in speech and sit within a seeded term's threshold: "constant" scores 0.80
against "decongestant", "perfusion" 0.84 against "percussion", and
"escalation" and "influence" sound like "auscultation" and "influenza". The
general rules in ``transcript_correction`` cover the rest ("ever" is not
"fever", "follows" is not "follow-up"); ``tests/data/common_english_words.txt``
and a run over a general English word list are the sweeps that find the next
one.
"""

# What follows "hypo" or "hyper" in the words above, by its first letters
# ("hyper|tensi|on"), then in other common words and as a transcriber hears it.
_PREFIXED_WORD = re.compile(r"hyp(?:o|er)(\w{3,5})")
_REMAINDERS: frozenset[str] = frozenset(
    match[1] for match in map(_PREFIXED_WORD.match, CLINICAL_TERMS) if match
) | frozenset(
    """
    tenshu tentio glyc glisee glysee gleyc thirio kali natri mobil troph lipid plas sensi reflex
    volaem volem perfus uric activ acusis aesthe esthe emesis manic pnoea pnea keratot pituit
    """.split()
)
_PREFIX_START = r"h(?:y|i|ie|ye|ay|igh|igher|eigh)pp?"
# "e", "a", "i" or "u" and an "r" is "hyper"; an "o" is "hypo". "por", "power" and
# "pro" could be either, so they are neither.
_HYPER_SOUND = r"(?:[eaiu]{1,2}r+|r(?!o))e?"
_HYPO_SOUND = r"e?o(?!o*u?r|wer)(?:le|e|w|h)?"
_BEFORE_REMAINDER = f"(?={'|'.join(sorted(_REMAINDERS))})"
_ANY_PREFIX = re.compile(f"{_PREFIX_START}(?:({_HYPER_SOUND})|{_HYPO_SOUND})")
_NAMED_PREFIX = re.compile(
    f"{_PREFIX_START}(?:({_HYPER_SOUND}){_BEFORE_REMAINDER}|{_HYPO_SOUND}{_BEFORE_REMAINDER})"
)
_LITERAL_PREFIX = re.compile(r"hyp(?:o|(er))")
_NON_LETTERS = re.compile(r"[^a-z]+")

PROTECTED_WORDS: frozenset[str] = MEDICINE_NAMES | CLINICAL_TERMS | COMMON_WORDS

# Endings that make another form of the same word: "hypoglycaemic" and
# "hypoglycaemia's" say "hypoglycaemia", "quinines" says "quinine". Longest
# first, and only where a stem of at least _MIN_STEM letters is left, so a
# short word is never folded into a different one.
_INFLECTIONS: tuple[str, ...] = ("ically", "ical", "ics", "ias", "ic", "ia", "ae", "es", "s", "a", "e")
_MIN_STEM = 5
_EDGE_MARKS = re.compile(r"^[\W_]+|[\W_]+$")


def fold_word(token: str) -> str:
    """A token as the word it spells: casefolded, a possessive dropped,
    hyphens and apostrophes removed ("Hypo-glycaemia's" -> "hypoglycaemia")."""
    folded = str(token or "").casefold().replace("\u2019", "'")
    # Quotes and dashes a transcript may wrap a word in are not part of it.
    folded = _EDGE_MARKS.sub("", folded)
    if folded.endswith("'s"):
        folded = folded[:-2]
    return folded.replace("-", "").replace("'", "")


def word_stem(word: str, min_stem: int = _MIN_STEM) -> str:
    """The word with one inflectional ending removed: the key two forms of
    one word share ("hypoglycaemic", "hypoglycaemia" -> "hypoglycaem")."""
    for ending in _INFLECTIONS:
        if word.endswith(ending) and len(word) - len(ending) >= min_stem:
            return word[: -len(ending)]
    return word


PROTECTED_STEMS: frozenset[str] = frozenset(word_stem(word) for word in PROTECTED_WORDS)


def protected_stem(token: str) -> str | None:
    """The stem of the protected word ``token`` is a form of, else None.

    Exact spellings, plurals, possessives, hyphenated spellings and the
    adjective of a condition ("hypokalaemic") all count: each says the
    protected word, and none of them is a misrecognition of another term.
    """
    stem = word_stem(fold_word(token))
    return stem if stem in PROTECTED_STEMS else None


# Letters UK and US (or older and newer) names of one thing differ in:
# "hypoglycaemia" and "hypoglycemia", "cefalexin" and "cephalexin".
_SPELLING_VARIANTS: tuple[tuple[str, str], ...] = (
    ("ae", "e"), ("oe", "e"), ("ph", "f"), ("th", "t"), ("ch", "c"), ("y", "i"),
)


def _term_key(word: str) -> str:
    key = fold_word(word)
    for variant, shared in _SPELLING_VARIANTS:
        key = key.replace(variant, shared)
    # "anemia" is a letter shorter than the word the usual minimum is set for.
    return word_stem(key, _MIN_STEM - 1)


_TERM_KEYS: frozenset[str] = frozenset(_term_key(word) for word in MEDICINE_NAMES | CLINICAL_TERMS)


def read_words(words: list[str], known: Callable[[str], bool]) -> Iterator[tuple[str, ...]]:
    """Each word in order, and two together where they spell a known word a
    transcriber split: ("un", "well", "unwell").

    The parts stay beside the whole, which may be there by chance ("may be low" is
    not "below"). "a" and "an" never join the next word: "a typical pain" and
    "atypical pain" sound the same and say the opposite.
    """
    index = 0
    while index < len(words):
        pair = words[index : index + 2]
        if len(pair) == 2 and pair[0] not in ("a", "an") and known("".join(pair)):
            yield (*pair, "".join(pair))
            index += 2
        else:
            yield (words[index],)
            index += 1


def stated_terms(words: list[str]) -> list[str]:
    """Every medicine and clinical term the words name, in order, one key for all
    forms and spellings of a term. ``COMMON_WORDS`` name none: "inflation" is what
    a transcriber writes for "inflammation"."""
    readings = read_words(words, lambda word: _term_key(word) in _TERM_KEYS)
    return [key for *_, word in readings if (key := _term_key(word)) in _TERM_KEYS]


def stated_prefixes(words: Iterable[str], *, any_remainder: bool = False) -> list[str]:
    """Every "hypo" and "hyper" the words say, in order.

    The two state opposite findings, so nothing may turn one into the other. One
    spelled out in a word always counts. One split or respelled across words
    ("hi per tension", "high po glycaemia") counts when what follows it is
    something the prefix is said of, so "hip operation" and "high potassium"
    say neither. ``any_remainder`` drops that condition, for a caller that has
    already matched the words to such a term.
    """
    pattern = _ANY_PREFIX if any_remainder else _NAMED_PREFIX
    parts = [part for word in words for part in _NON_LETTERS.split(word.casefold()) if part]
    kinds: list[str] = []
    for index, part in enumerate(parts):
        spelled = [match[1] for match in _LITERAL_PREFIX.finditer(part)]
        if not spelled:
            split = pattern.match("".join(parts[index:]))
            spelled = [split[1]] if split else []
        kinds.extend("hyper" if hyper else "hypo" for hyper in spelled)
    return kinds
