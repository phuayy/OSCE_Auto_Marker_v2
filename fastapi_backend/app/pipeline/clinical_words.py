"""Clinical words the corpus corrector takes as said, never as a misrecognition.

A speech model does not misspell clinical vocabulary. When it mishears a term it
decodes ordinary words that sound right ("para set a mole"), so a transcript word
that spells one of these was heard, and the speaker said it. ``transcript_correction``
never rewrites it into a different corpus term: turning "quinine" into the corpus's
"quinidine", or "hypotension" into "hypertension", would hand the scorers something
the student never said, always in the direction of the expected answer.

One lowercase token per entry. Medicines by generic name (INN, with the British and
US spellings a clinician may use), a combination by its co-name ("co-amoxiclav"), an
"X acid" by its first word ("tranexamic"). Then conditions, symptoms and signs,
anatomy, investigations and drug classes, with a plural where the plural is what
people say ("palpitations"). Everyday English words are left out on purpose, clinical
ones included ("pain", "block", "mole", "tension"): they are what a transcriber breaks
a term into, so protecting them would switch the corrector off.
"""
from __future__ import annotations

_MEDICINES = """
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
    benralizumab benserazide benzocaine benzonatate benzylpenicillin betahistine
    betamethasone bevacizumab bezafibrate bictegravir bilastine bisacodyl bisoprolol
    bleomycin bortezomib brivaracetam bromocriptine budesonide bumetanide bupivacaine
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
    oxazepam oxcarbazepine oxybutynin oxycodone oxymetazoline oxytetracycline oxytocin
    paclitaxel paliperidone pancreatin pantoprazole paracetamol paroxetine pembrolizumab
    penicillin pentazocine perindopril permethrin pethidine phenelzine phenobarbital
    phenobarbitone phenoxymethylpenicillin phenylephrine phenytoin pholcodine
    phytomenadione picosulfate pilocarpine pindolol pioglitazone piperacillin piroxicam
    pitavastatin pivmecillinam pizotifen polymyxin posaconazole povidone pramipexole
    prasugrel pravastatin praziquantel prazosin prednisolone prednisone pregabalin
    prilocaine primaquine primidone probenecid procaine prochlorperazine progesterone
    proguanil promethazine propafenone propofol propranolol propylthiouracil protamine
    pseudoephedrine pyrantel pyrazinamide pyridostigmine pyridoxine quetiapine quinapril
    quinidine quinine rabeprazole raloxifene raltegravir ramipril ranitidine ranolazine
    rasagiline remdesivir remifentanil repaglinide ribavirin riboflavin rifabutin
    rifampicin rifampin rifaximin rilpivirine riluzole risedronate risperidone ritonavir
    rituximab rivaroxaban rivastigmine rizatriptan rocuronium roflumilast ropinirole
    ropivacaine rosiglitazone rosuvastatin rotigotine roxithromycin rupatadine
    sacubitril salbutamol salmeterol saxagliptin secukinumab selegiline semaglutide
    senna sertraline sevoflurane sildenafil silodosin simethicone simeticone simvastatin
    sirolimus sitagliptin sofosbuvir solifenacin somatropin sotalol spironolactone
    streptokinase streptomycin succinylcholine sucralfate sufentanil sugammadex
    sulfadiazine sulfamethoxazole sulfasalazine sulphasalazine sulpiride sumatriptan
    suxamethonium tacrolimus tadalafil tamoxifen tamsulosin tapentadol tazobactam
    tedizolid teicoplanin telmisartan temazepam temocillin tenecteplase tenofovir
    terazosin terbinafine terbutaline teriparatide terlipressin testosterone tetracaine
    tetracycline thalidomide theophylline thiamazole thiamine thiopental thyroxine
    ticagrelor ticarcillin tigecycline timolol tinidazole tinzaparin tiotropium
    tirzepatide tizanidine tobramycin tocilizumab tolbutamide tolterodine topiramate
    torasemide torsemide tramadol trandolapril tranexamic tranylcypromine trastuzumab
    trazodone tretinoin triamcinolone triamterene trimethoprim tropicamide trospium
    ulipristal umeclidinium ursodeoxycholic ustekinumab valaciclovir valacyclovir
    valganciclovir valproate valsartan vancomycin vardenafil varenicline vasopressin
    vecuronium vedolizumab velpatasvir venlafaxine verapamil vilanterol vildagliptin
    vinblastine vincristine voriconazole vortioxetine warfarin xylometazoline
    zafirlukast zanamivir zidovudine ziprasidone zoledronate zoledronic zolmitriptan
    zolpidem zonisamide zopiclone zuclopenthixol
"""

_CLINICAL_TERMS = """
    abdomen abruption achalasia acidosis acne adenoma adenomyosis adrenal agnosia
    akathisia albumin alkalosis alopecia alveoli alveolus amblyopia amenorrhea
    amenorrhoea amnesia amylase amyloidosis anaemia analgesic analgesics anemia aneurysm
    angina angiogram angiography angioplasty anisocoria anorexia anosmia antacid
    antacids antibiotic antibiotics anticoagulant anticoagulants anticonvulsant
    anticonvulsants antidepressant antidepressants antiemetic antiemetics antiepileptic
    antiepileptics antifungal antigen antihistamine antihistamines antihypertensive
    antihypertensives antiplatelet antipsychotic antipsychotics antipyretic antipyretics
    antispasmodic antiviral antivirals anuria anxiolytic anxiolytics aorta aphagia
    aphasia apnea apnoea appendectomy appendicectomy appendicitis apraxia arrhythmia
    arteriosclerosis arthralgia arthritis arthroscopy ascites asthma astigmatism ataxia
    atelectasis atheroma atherosclerosis atrium auscultation bacteraemia bacteremia
    bacteriuria balanitis benzodiazepine benzodiazepines bilirubin biopsy blepharitis
    borborygmi bradyarrhythmia bradycardia bradykinesia bradypnea bradypnoea brainstem
    bronchi bronchiectasis bronchiole bronchioles bronchiolitis bronchitis
    bronchodilator bronchodilators bronchoscopy bronchus brucellosis bruit bulimia
    bursitis cachexia caecum candidiasis cannulation capsulitis carcinoma cardiomegaly
    cardiomyopathy cardioversion carotid cataract catheterisation catheterization cecum
    celiac cellulitis cerebellum cerebrum cervix chalazion cholangitis cholecystectomy
    cholecystitis choledocholithiasis cholelithiasis cholera cholestasis cholesterol
    chorea cirrhosis claudication clavicle coccyx cochlea coeliac colectomy colitis
    colonoscopy colostomy concussion conjunctiva conjunctivitis constipation cornea
    corticosteroid corticosteroids costochondritis cranium creatinine crepitations
    crepitus cyanosis cystitis cystoscopy decongestant decongestants defibrillation
    delirium dementia dermatitis dermatomyositis dialysis diaphoresis diaphragm diarrhea
    diarrhoea diphtheria diplopia diuretic diuretics diverticulitis diverticulosis
    duodenitis duodenum dysarthria dysdiadochokinesia dysentery dysgeusia dyskinesia
    dyslexia dysmenorrhea dysmenorrhoea dyspareunia dyspepsia dysphagia dysphasia
    dyspnea dyspnoea dyspraxia dystonia dysuria ecchymosis echocardiogram eclampsia
    ectopic eczema edema electrocardiogram electroencephalogram embolism emphysema
    empyema encephalitis encephalopathy endocarditis endocardium endometrial
    endometriosis endometritis endoscopy enuresis eosinophils epicardium epididymitis
    epiglottis epiglottitis epilepsy epistaxis erythema erythrocytes esophagitis
    esophagus exophthalmos fasciculation fasciculations fasciitis femoral femur ferritin
    fibrillation fibroids fibroma fibromyalgia fibrosis fibula flatulence fundoscopy
    galactorrhea galactorrhoea gastritis gastroenteritis gastroparesis gastroscopy
    giardiasis gingivitis glaucoma glioblastoma glioma glomerulonephritis glucose
    glycosuria gout gynaecomastia gynecomastia haematemesis haematochezia haematocrit
    haematoma haematuria haemochromatosis haemodialysis haemoglobin haemophilia
    haemoptysis haemorrhage haemorrhoids haemothorax halitosis hematemesis hematochezia
    hematocrit hematoma hematuria hemianopia hemianopsia hemiparesis hemiplegia
    hemochromatosis hemodialysis hemoglobin hemophilia hemoptysis hemorrhage hemorrhoids
    hemothorax hepatitis hepatojugular hepatomegaly hepatosplenomegaly hernia herpes
    hippocampus hirsutism humerus hydrocele hydrocephalus hydronephrosis hyperactivity
    hyperacusis hyperaesthesia hyperaldosteronism hypercalcaemia hypercalcemia
    hypercapnia hypercholesterolaemia hypercholesterolemia hypercoagulability
    hyperemesis hyperesthesia hyperglycaemia hyperglycemia hyperhidrosis hyperkalaemia
    hyperkalemia hyperlipidaemia hyperlipidemia hypermagnesaemia hypermagnesemia
    hypermetropia hypernatraemia hypernatremia hyperopia hyperparathyroidism
    hyperphosphataemia hyperphosphatemia hyperplasia hyperprolactinaemia
    hyperprolactinemia hyperpyrexia hyperreflexia hypersensitivity hypertension
    hyperthermia hyperthyroidism hypertonia hypertriglyceridaemia hypertrophy
    hyperuricaemia hyperuricemia hyperventilation hypervolaemia hypervolemia
    hypoaesthesia hypoalbuminaemia hypoalbuminemia hypoaldosteronism hypocalcaemia
    hypocalcemia hypocapnia hypoesthesia hypoglycaemia hypoglycemia hypogonadism
    hypokalaemia hypokalemia hypomagnesaemia hypomagnesemia hyponatraemia hyponatremia
    hypoparathyroidism hypophosphataemia hypophosphatemia hypopituitarism hypoplasia
    hyporeflexia hypotension hypothalamus hypothermia hypothyroidism hypotonia
    hypoventilation hypovolaemia hypovolemia hypoxaemia hypoxemia hypoxia hysterectomy
    icterus ileitis ileostomy ileum ilium immunoglobulin impetigo incontinence
    infarction infertility influenza insipidus insomnia intubation intussusception
    iritis ischaemia ischemia jaundice jejunum jugular keratitis keratoconus
    ketoacidosis kyphosis labyrinthitis laparoscopy laparotomy laryngitis larynx
    laxative laxatives leptospirosis lethargy leucocytes leucocytosis leucopenia
    leucorrhoea leukaemia leukemia leukocytes leukocytosis leukopenia leukorrhea lipase
    lipoma lipoprotein listeriosis lordosis lupus lymphadenopathy lymphedema lymphocytes
    lymphocytosis lymphoedema lymphoma malaise malaria mammogram mammography mandible
    mastectomy mastitis maxilla measles melaena melanoma melasma melena mellitus
    meninges meningioma meningitis menopause menorrhagia mesentery mesothelioma
    metacarpal metatarsal metrorrhagia migraine miosis miscarriage mononucleosis myalgia
    myasthenia mydriasis myelofibrosis myeloma myelopathy myocarditis myocardium
    myoclonus myopathy myopia myositis narcolepsy nasopharynx nausea necrosis
    nephrectomy nephritis nephrolithiasis nephropathy nephrosis neuralgia neuritis
    neuroblastoma neuropathy neurosis neutropenia neutrophils nocturia nystagmus
    odynophagia oedema oesophagitis oesophagus oligomenorrhea oligomenorrhoea oliguria
    ophthalmoscopy opiate opiates opioid opioids orchitis oropharynx orthopnea
    orthopnoea orthostatic osteoarthritis osteomalacia osteomyelitis osteopenia
    osteoporosis otalgia otitis otorrhea otorrhoea otoscopy palpation palpitation
    palpitations pancreas pancreatitis pancytopenia papilledema papilloedema
    paraesthesia paraesthesiae paraparesis paraplegia parathyroid paresthesia
    paresthesias parkinsonism parotitis patella pelvis percussion pericarditis
    pericardium perineal perineum periodontitis peritoneum peritonitis peroneal
    pertussis petechiae phalanges phalanx pharyngitis pharynx phlebitis phonophobia
    photophobia pituitary placenta pleura pleurisy pneumonia pneumonitis pneumothorax
    polycythaemia polycythemia polydipsia polymyalgia polymyositis polyphagia polyuria
    popliteal postural preeclampsia presbycusis presbyopia presyncope previa
    procalcitonin proctitis proptosis prostatectomy prostatitis proteinuria pruritus
    pseudogout psoriasis psychosis ptosis purpura pyelonephritis pyrexia pyuria
    quadriplegia rabies radiculopathy rectum reticulocytes retina retinopathy rheumatica
    rhinitis rhinorrhea rhinorrhoea rhonchi rickets rosacea rubella sacrum salmonellosis
    salpingitis sarcoidosis sarcoma scabies scapula schistosomiasis schizophrenia
    sciatica sclera scleroderma sclerosis scoliosis scotoma scrotum scurvy seminoma
    sepsis septicaemia septicemia sigmoid sigmoidoscopy sinusitis sjogren spasticity
    spirometry splenectomy splenomegaly spondylitis spondylolisthesis spondylosis
    steatorrhea steatorrhoea stenosis sternum stomatitis strabismus stridor subclavian
    syncope synovitis tachyarrhythmia tachycardia tachypnea tachypnoea tendinitis
    tendonitis tenesmus tenosynovitis teratoma testicle testis tetanus tetraplegia
    thalassaemia thalassemia thorax thrombocytopenia thrombocytosis thromboembolism
    thrombolysis thrombophlebitis thrombosis thyroid thyroidectomy tibia tinnitus
    tonsillectomy tonsillitis toxoplasmosis trachea tracheitis tracheostomy transaminase
    trichomoniasis triglycerides troponin tuberculosis tympanic typhoid ulna ureter
    urethra urethritis urinalysis urolithiasis urticaria uterus uveitis vagina vaginitis
    varicella varices varicocele vasculitis vasectomy ventricle vertebra vertebrae
    vertigo viraemia vitiligo volvulus vulva vulvovaginitis
"""

CLINICAL_WORDS: frozenset[str] = frozenset(_MEDICINES.split() + _CLINICAL_TERMS.split())
