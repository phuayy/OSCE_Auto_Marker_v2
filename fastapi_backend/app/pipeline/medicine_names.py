"""Clinical words the corpus corrector takes as said, never as a misrecognition.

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
``PROTECTED_WORDS`` is what the corrector reads.
"""
from __future__ import annotations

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
    promethazine propafenone propofol propranolol propylthiouracil protamine pyrantel
    pyrazinamide pyridostigmine pyridoxine quetiapine quinapril quinidine quinine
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
    paraplegia pericardial pericarditis peritoneal peritonitis pharyngitis pleural
    pleuritis pyelonephritis quadriplegia sarcoma septicaemia septicemia tachycardia
    tachypnea tachypnoea tonsillitis ureter urethra urethritis
    """.split()
)

PROTECTED_WORDS: frozenset[str] = MEDICINE_NAMES | CLINICAL_TERMS
