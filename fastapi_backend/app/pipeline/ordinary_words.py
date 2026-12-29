"""Ordinary English words the corpus corrector takes as said.

A corpus is whatever an administrator types, and a clinical term sits within
the matcher's thresholds of plain words: "injection" is 0.89 similar to a corpus
"infection", "station" sounds like "statin". Neither spelling nor sound tells
such a word from a misrecognition, so the word itself has to be known:
``transcript_correction`` never rewrites one said on its own, nor several that
only together sound like a term ("my gran had" is not "migraine").

The price is a term transcribed as nothing but real words ("met for men" for
"metformin"), which stays as transcribed. One word that is not here ("para set a
mole", "nasal blog") is what marks a misrecognition, so leave out words nobody
says in a consultation.

The known limit is the other side of that: an ordinary word missing from this
list can still be rewritten into a term it resembles, and no list is complete.
A word found rewritten in a transcript is added here.

Base forms are enough: ``is_ordinary_word`` folds a regular ending, so "station"
covers "stations" and "feed" covers "feeding". Written for this project from
everyday and consultation vocabulary, UK and US spelling. Real words only, never
a misspelling, and no name of a medicine: those are ``medicine_names``.
"""
from __future__ import annotations

from collections.abc import Iterable

from app.pipeline.medicine_names import fold_word

# Longest first; a stem keeps at least _MIN_STEM letters, so a short word is
# never folded into a different one.
_ENDINGS: tuple[str, ...] = (
    "ingly", "ings", "edly", "ers", "ing", "ies", "ied", "ed", "es", "ly", "er", "s", "d", "e", "y",
)
_MIN_STEM = 4

ORDINARY_WORDS: frozenset[str] = frozenset(
    """
    a abandon abdication abdomen abdominal ability ablation able abortion about above
    abroad abscess abscond absence absent absolute absorb abuse abusive academic
    acceleration accelerator accent accept acceptable access accident acclimation
    accommodate accommodation accompany accomplish account accountant accurate
    accusation accuse ace ache achieve aching achy acid acidic acidity acidosis
    acknowledge acne acquire acquisition across act acted acting action activate
    activation active activity actor actress acts actual adapt adaptation add added
    addict addiction adding addition address adds adenoid adequate adjudicate
    adjudication adjust admin admiration admire admission admit admitted adopt adoption
    adore adulation adult advance advantage adventure advertise advertisement advice
    advise advisory affair affect affection affiliation affluence afford afraid after
    afternoon afterwards again against age aged ageing agency agent ages aggression
    aggressive aging agitated agitation ago agonise agony agree agreement ah ahead aim
    aimed aims aint air aircraft airport airs alarm album alcohol alcoholic alert align
    alike alive all allege allergen allergic allergy alliteration allocated allocation
    allow allowance almond almost alone along alongside already alright also alter
    alteration alternative although altogether always am amazing ambition ambulance
    amendment ammunition among amount amputate amputation amuse an anaesthetic
    anaesthetist anagram anal analyse analysis anarchist anchored anchovy ancient and
    anemic anesthetic anger angiography angle angriest angry angst animal ankle
    annotation announce announcement annoy annual anodes anorexia anorexic another
    answer antacid anticipate anticipation antipodes anus anxieties anxious any anybody
    anymore anyone anything anyway anywhere apart apartment apologise apologize apology
    apostate app apparent appeal appear appearance appendectomy appendices appendix
    appetite applauding apple applicant application appoint appointment apportion
    appreciate appreciation apprentice apprenticeship approach appropriate approval
    approve approximation apps apricot april apron arch archery architect are area arent
    argue argument arise arm armpit arms army around arrange arrangement arrest arrival
    arrive arrow arsenal art artery arthritic article articulation arts as asbestos
    ascertain ashamed ashtray aside ask asked asking asks asleep aspect aspersion
    asphyxia aspirant aspirated aspiration aspirator aspire assemble assembly assert
    assertion assess assessment asset assign assignment assist assistance assistant
    associate association assume assumption assure asthmatic asylum at ate athlete
    atmosphere atomic attach attack attempt attend attendance attention attic attitude
    attorney attract attraction attractive aubergine audience audio audit audition
    august aunt auntie auscultate auscultatory author authorisation authority autism
    autistic auto automatic automatically autumn availability available average aviation
    avocado avoid awake award away awful awkward babies baby babysitter back backache
    background backside backtracked backup backward bacon bad badge badly badminton bag
    bagged bags bake baker baking balance balcony bald baldness balking ball ballast
    ballgowns balloon ballot ban banana band bandage bang banister bank banner bans bar
    barber bare bargain baring barista barnacle baronet barred barrier barrister bars
    barstool bartender base basement bash basic basin basing basis basket basketball bat
    batch bath bathroom bats batted battery battle be beach bead beam bean bear beat
    beautician beautiful beauty became because become bed bedding bedroom beds bedtime
    bedwetting bee beef been beep beer bees beetroot before began begged begin beginning
    begs begun behalf behave behavior behaviour beheading behind beholding being belch
    belief believe belittling bell bellyache bellybutton belong below belt bemoan bench
    bend beneath benefit bent bereaved bereavement beside best bet bets better between
    bewildering beyond bias bicycle bid bidding bids big bigger biggest bike biking bile
    bill billion bimonthly bin bind binge binman binned bins biopsy bipolar bird birth
    birthday birthmark biscuit bit bite biting bits bitten bitter black blackberry
    blackened blackheads blackish blackness blackout bladder blade blame blank blanket
    blasting blathering blazing bleaching bleak bleakness bleat bleed bleep blemish
    blend bless blighting blind blindness blink blister blitzing bloat bloatedness block
    blockade blonde blood bloodshot bloodstream blotchy blotting blouse blow bludgeon
    blue blueberry blueish bluetongue bluish blunting blur blurriness blurry blurting
    blush bluster board boat body boil bold boldness bolognese bolster bolting bomb
    bondage bone bonus book booster boot border bore boring born borrow boss both
    bothersome bottle bottlefeed bottom bought boulder bounce bound boundary bow bowel
    bowl bows box boxes boy boyfriend boys bra brace bracelet bracket brag braid brain
    braise brake branch brand bras brave brazen bread break breakdown breakfast breakout
    breast breastbone breastfeed breath breathless breathlessness breed breeze brick
    bridge brief bright brilliant bring briquette bristled brittle broad broadcast
    broaden brocade broccoli broke broken bronchi bronchitic bronchoscopy bronchus
    bronze brother brought brown brownish brownout browse bruise brunches brunette brunt
    brush bubble bucket buckling bud budding budge budget bug bugged bugs build built
    bulb bulimia bulimic bulk bulkhead bulkiness bulldozing bullet bully bump bunch
    bundle bungalow bunged bungle bunion burden burgeon burger burial burn burnish burnt
    burp burst bury bus buses bush business bustle busy but butcher butter buttock
    button buy buying buys buzz by bypass byte cabbage cabin cabinet cable cache cake
    caking calculate calculation calendar calf calibration calisthenics call callosity
    callousness callus calm calmness calorie calves came camera camp campaign campus can
    cancel cancellation cancelled cancer cancerous candid candidate candle cannabis
    canned cannot cannula cannulate cans cant cantankerous cap capable capacity capital
    capitulate capped cappuccino caps capsize capsule captain caption capture car
    caravan carbon carbuncle card cardigan cardiogram care careful caregiver careless
    carer caretaker caring carpet carriage carrier carrot carry cars cart cartilage
    cascade case cash cashew cashier casing casserole cast castle casual casualty cat
    catarrh catch category caterer catheter cats caught cauliflower cause caution cavort
    ceiling celebrate celebration celery cell cellar cellulitis censor cent centimetre
    central centre century cereal certain certificate cervical cervix cessation chain
    chair challenge chamber champagne chance change channel chapter character charge
    charity charm chart chase chat chatter cheap cheapest cheat check checklist cheek
    cheerful cheers cheese chef chemical chemist chemotherapy cheque cherry chest chew
    chicken chickenpox chickpea chide chief chilblain child childhood childminder
    children chill chilli chin chip chiropractor chocolate choice choke cholesterol
    choose chose chosen christmas chuckle chunk church cider cigar cigarette cinching
    cinema circle circuit circulation circumcision circumstance cirrhotic citation cited
    cities citizen city civil civilisation claim clammy clarification clarify clash
    class classic classification classroom clatter clean clear clearance clench clerical
    clerk clever click client climate climb clinch clinic clinical clip clipping cloak
    clock clockwise clog clogged close closeness clot clothes cloud cloudiness club
    clucks clue clumsiness clumsy clunk clutter coach coal coalesce coalition coast coat
    coax cobblestone cocaine cocktail coconut cod coddle code coding cods coeducation
    coffee cognizant cohort coil coin coincidence cola cold coldness colicky coliseum
    collaboration collapse collar collarbone colleague collect collection college
    collision collocation collusion colon colonoscopy color colour column comb
    combination combine come comedy comfort comfortable comical coming command comment
    commercial commingle commission commit commitment committed committee common
    commonality commotion commune communication community commute companion company
    compare comparison compassion compatible compensation compete competition
    competitive compilation compile complacent complain complaint complete completion
    complex complexity complicate complication component compose composition compound
    comprehension compress compression compromise compulsion compulsive computation
    computer conceal conceive concentrate concentration concept conception concern
    concert concession conclusion concoction concrete concurrent concussed concussion
    condensation condition conditional condom conduct conductivity confection conference
    confess confession confidence confident confidential configuration configure confirm
    confirmation conflict confrontation confuse confusion congealed congested congestion
    congratulate congratulations conjunction conjunctiva conjunctive conjure connect
    connection connectivity conniption connotation conscious conscription consecutive
    consent consequence conservation conservative conservatory consider considerable
    consideration consigned consist consistent consolation console consolidation
    conspiracy constantly constellation consternation constipate constipation
    constitution constrict constriction construct construction consult consultant
    consultation consume consumption contact contagious contain contamination
    contemplation content contest contestant context contiguous continence continent
    contingency continual continuation continue continuous contort contortion
    contraceptive contract contraction contradiction contraption contrary contrast
    contravene contravention contribute contribution contrition control convenient
    convention conventional conversation conversion convert conviction convince convulse
    convulsion cook cookie cool cooperate cooperation coordination cope copied coping
    copper copy cordial core corn cornea corollary corporation correct correction
    correlation correspond corridor corrode corrosion corrupt corruption cost costume
    cottage cotton couch cough could couldnt council counsellor counselor count
    counteract counteraction country countryside couple courage courgette courier course
    court cousin cover cow cower cows crack crackle cramp crash crawl crazy creak cream
    create creation creative creator creature credential credit creep cremation crew
    cricket cried crime criminal crinkle cripple crisis crisp criteria criterion critic
    critical criticise criticism croak crop cross crotch crouch croup crowd crown
    crucial cruel cruise crumble crumple crunch crush crusty crutch cry crying cucumber
    cuddle cuff cultivation culture cup cupboard cupped cups curb cured curing curious
    current curry cursor curtain curve cushion custard custom cut cute cuts cutting
    cuttlefish cycle cynical cyst cystic dad daddy dads daily dainty dairy damage damp
    dampness dance dander dandruff danger dangerous dangle dare daring dark dart dash
    dashboard data database date dating daughter day days daytime dead deadline deaf
    deafness deal dealt dear death debate debit debt debug debut decade decapitate
    decapitation december decent decide decision declaration declare decline decode
    decompress decompression decorate decoration decrease dedicate dedication deduction
    deep default defeat defecate defence defend defer define definite definition
    deflation deformation deformity degrade degree dehydrated dehydration delay
    delegation delete deletion deliberate delicate delicious delight delirious deliver
    delusion delusional demand demonstrate demonstration dense density dentist denture
    deny department departmental departure depend dependency dependent depiction deplete
    deploy deposit depot depreciate depreciation depress depressant depressive depressor
    deprivation depth deputise deputy derived describe description desensitise
    desensitize desert deserve design desire desk desperate desperation dessert
    destination destroy destruction destructive detail detect detection detention
    deteriorate deterioration determination determine develop development deviation
    device devote devotion diabetic diagnose diagnosis dialog dialogue dialysing
    diameter diary dictation diction dictionary did didnt died dies diet dietary
    dietitian differ difference different difficult dig digest digestion digestive
    digging digital dignity digression digs dilate dilation dinette dinging dinner
    dinnertime direct direction director dirt disability disabled disagree disappear
    disappoint disappointment disaster discard discern discharge discipline
    discoloration discolour discomfort discount discover discretion discuss discussion
    disease dish dishrag disinfected disk dislike dislocate dislocation dismiss disorder
    dispatch dispersal dispersion display dispose dispute disruption dissection dissent
    dissertation distance distinct distinguish distract distractible distraction
    distress distribute distribution district disturb disturbance divide division
    divorce divulge dizzily dizziness dizzy do docile doctor document does doesnt dog
    dogs doing dollar domain domestic donate donation done donor dont door dopey dosage
    dose dosing double doubt down downlight download downscaling downside downstairs
    downtown dozen dozing draft drag drain drama dramatic drank draw drawn dreadful
    dream dreamier dress drew dribble dried drift drill drink drip dripping drive driven
    drool droop drop dropped drove drown drowsiness drowsy drug drum drunk drunken dry
    dryness duck duckling due dues dull dullness dumb dumbness duplicate duplication
    durable duration durian during dust dustman dustmite duty duvet dwindle dying
    dynasty each eager ear eardrum earlier earlobe early earn earring ears earth
    earthbound earwax ease easing east easy eat eaten eating eats echo echocardiography
    economic economy ecstasy edge edgily edginess edging edgy edit edition editor
    educate education effect effective efficient effluence effort effusion egg eggs
    eight eighteen eighth either ejaculate ejection elbow elderly elect election
    electoral electric electrical electrician electricity electronic element elephant
    elevation elevator eleven eligible eliminate elimination else elsewhere email
    embarrass embarrassment embedded emergency emigration emission emotion emotional
    emphasis employ employee employment emptiness empty emulation enable encode
    encounter encourage encouragement encrypted end ended ending endorse endoscopy ends
    endurance enema enemy energy enforced engage engagement engine engram enjoin enjoy
    enjoyable enormous enough enquire ensure enter entertain entertainment enthusiasm
    entice entire entity entrance entreaty entry enunciation envelope environment
    envision epileptic equal equation equipment equivalent er eradicate eradication
    erection erm erosion error eruption erythrocytes escape eschew especially espresso
    essay essential establish establishment estate esteem estimate eternal evacuation
    evaluation evaporation evasion even event eventually ever everybody everyday
    everyone everything everywhere evict eviction evidence evident evil evocation
    evolution evolutionary exact exaggeration exam examination examine example
    exasperation excavation exceed excellent except exception exceptional excess
    excessive exchange excite excitement exclamation exclude exclusion excruciating
    excuse execute execution exemption exercise exertion exhaust exhaustion exhibition
    exist existence exit expand expansion expect expectation expedience expedition
    expense expensive experience experiment experimentation expert expertise expiration
    expiry explain explanation explicit explode exploitation exploration explore
    explosion export expose exposition exposure express expression extend extension
    extensive extent external extinction extra extract extraction extradition
    extraordinary extreme extrusion eye eyeball eyebrow eyelash eyelid eyes eyesight
    face facilitation facility facing fact faction factor fade fading faeces fail
    failure faint fair faith faithless fake faking fall fallen false falseness familiar
    family famous fan fancy fanned fans fantastic far farm fart farther fascinating
    fascination fashion fast fasten fat fatal fate father fatigue fatness fats fatty
    fault favor favorite favour favourite fear feast feather feature february feces fed
    fee feed feedback feel fees feet fell fellow felt female fence fermentation ferret
    fertile fertility festival fetch fever feverish feverishness few fewer fiance fiber
    fibre fiction fiddle fidget field fifteen fifth fifty fight figure file filing fill
    film filter filtration final finance financial find fine finger fingernail fingertip
    fining finish fire firefighter fireman firing firm firmness first fish fisherman
    fishmonger fissure fist fistula fit fitness fits fitted five fix fixation fixed
    fixing flag flake flame flash flat flatmate flatulence flavour flee flesh flew
    flexible flexion flies flight flinch flirtation float flood floor florist floss
    flour flow flown flu fluctuation fluid flus flush flutter fly focus fog fogginess
    foggy fold folk follow food fool foolish foot footage football for forbid force
    forcemeat forearm forecast forehead foreign foreman forest forever forgery forget
    forgetful forgetfulness forgetting forgive forgot forgotten fork form formal format
    formation formatting formula formulation fornicate forth fortnight fortunate fortune
    forty forward fought foul found foundation four fourteen fourth fraction fractured
    fragile fragment frame frantic frazzled freckle free freedom freeze frequency
    frequent fresh friction friday fridge friend friendship fright frighten from front
    frost frostbite frown froze frozen fruit frustrate frustration fry fudge fuel full
    fullness fumes fumigate fun function functional fund fundamental funeral funny fur
    furniture further furthest fusion fuss fussiness future gag gagged gags gain gait
    gallbladder gallery gallon game gammon gang gangrene gap gaping gaps garage garbage
    garden gargle garlic gas gasped gassy gastroscopy gate gather gauge gave gaze gazing
    gear geese gelatine gender gene general generate generation generic generous genetic
    genetically genital gentle gentleman gentlemen genuine geolocation germination
    gesture get gets getting ghost giant giddiness giddy gift giggle gilt gin ginger
    gins girl girlfriend give given giving glaciate glad gladness glance gland glass
    glazing gleam glean glisten glitter global glossy glove glue gluing gluten glutinous
    glutton gnash gnaw go goal goat god godfather godmother gods goes goggles going gold
    golden golf gone good goodbye goodness gossip got gotten govern government grab
    grabbing grace graceful grade gradient gradual graduate graduation grain gram
    grammar gran grandad grandchild granddad granddaughter grandfather grandma
    grandmother grandpa grandparent grandson granny granola grape grapefruit graph grass
    grateful grave gravitation gray graze greasy great greedy green greenhouse greenish
    greet grew grey grief grieve grill grimace grind grip groan grocery groggy groin
    ground group grout grow growl grown growth grumble grumpiness grumpy grunt guarantee
    guard guess guest guidance guide guideline guillotine guilt guiltiness guitar gulch
    gulp gum gums gun guns gurgle gush gusty gut guts guy guys gym gymnastics gyms
    gyration habit habitant habitat habitation habituate had haddock hadnt haemorrhoid
    hailstone hair hairdresser hairless half halfway hall hallucinate hallucination
    hallway halves ham hammer hamstring hand handbag handful handkerchief handle
    handsome handwriting hang hangover happen happiness happy harbour hard hardness
    hardware hardwired harm harmful harmless harmony harsh harvest has hash hasnt hat
    hate hating hats haul haunt have havent having hay hayfever hazard hazelnut haziness
    hazy he head headspin headteacher heal health healthcare heap hear heart heartache
    heartbeat heartburn heat heatstroke heave heaven heavily heaviness hectic hed heed
    heel height held hell hello helmet help helpful helpless helplessness hemorrhoid
    hence hepatic hepatocyte her herb herbal here hereditary hernia heroin hers herself
    hes hesitate hesitation hibernation hiccup hid hidden hide hiding high highest
    highlight hike hiking hill him himself hinging hip hips hire hiring his hiss
    histamine historical history hit hits hitting hive hiya hmm hoarse hoarseness hobby
    hockey hold hole holiday hollow holy home homeless homework honest honey honour hook
    hoover hop hope hopeful hopeless hopelessness hoping hopped hops horrible horse
    horseriding hospital hospitalisation hospitalised hospitality host hot hotel hotness
    hots hour house household housemate housewife housework how however howl hows huddle
    hug huge hugged hugs hum human humid humiliation humming humour hundred hung hungry
    hunt hurry hurt husband hygiene hygienic hygienist hypotenuse hysterectomy i ice
    icing id idea ideal identical identification identifier identify identity idiot idle
    idling if ignorance ignore ill illegal illness illumination illusion illustrate
    illustration im image imagination imagine imitation immediate immense immersion
    immigrant immigration immune immunise immunity immutable impact impatient impetigo
    implant implement implementation implication imply import importance important
    impossible impotence impotent impress impression impressive improve improvement in
    inability inaction incarnation inception incessant inch incident incision incisor
    inclination include inclusion income incomplete incontinence incontinent
    inconvenience inconvenient incorrect increase incredible incubation indeed
    independence independent index indicate indication indicator indigestion indignation
    indirection individual indoor induce inducement induction industrial industry
    inefficient inevitable infancy infant infarct infarction infect infection infectious
    infector infertile infestation infill inflame inflammation inflammatory inflect
    inflection infliction inflow influencer influenza inform informal information
    informative infraction infusion ingrained ingredient inhabitant inhalation inhale
    inherit inheritance initial initiate initiative inject injection injector injunction
    injure ink inkling inks inn inner innocent innovation inns input inquiry inscription
    insect insert insertion inside insight insist insistence insolence insolent insomnia
    inspect inspection inspector inspiration inspire install installation instance
    instant instead instep instigate instigation instinct institute institution instruct
    instruction instrument insulation insult insurance insure intact intake integrate
    integration intelligence intelligent intend intense intensity intensive intent
    intention interact interaction interception intercourse interest interface interfere
    interference interjection intermittent intern internal international internet
    interpret interpretation interrupt interruption intersection interval intervene
    intervention interview intestine intimate intimation into intoned intoxication
    introduce introduction intrusion intuition invalid invasion invent invention
    inversion invest investigation investigatory investment invigilate invigorate
    invisible invite invocation invoke involution involve involvement iris iron
    irregular irritability irritable irritant irritate irritation is island isnt isolate
    isolation issue it itch itchiness item iteration its itself ive jab jabbed jabs
    jacket jail jam jammed jams january jar jarring jars jaundiced jaunt jaw jaws
    jealous jeans jelly jellyfish jerk jet jets jewellery jiggle jingle jitter job jobs
    jog jogged jogs join joint joke joking jolt journal journalist journey joy jubilant
    judder judge judgement judo juggle juice july jump jumpiness junction june jungle
    junior junk junkie jury just justice justification justify karate keen keep kept
    kerb ketchup kettle key keyboard keyed keys keystone kick kid kidded kidnap kidney
    kids kill kilo kilogram kilometre kiloton kind kindness king kipper kiss kit kitchen
    kits kitten knackered knead knee kneecap kneel knew knickers knife knives knock knot
    knotted know knowledge known knuckle label labor laboratory labour laceration
    lacewing lack lactating lad ladder ladies lads lady lager laid lake lamb lameness
    lamentation lamp land landlady landlord landscape lane language lap lapping laps
    laptop large largest laser lash last late later latest latte laugh laughter launch
    laundry law lawn laws lawyer lay layer laying layout lays laziness lazy lead
    leadership leaf leaflet leak leakage lean leap learn learnt lease least leather
    leave lecture led leek leering left leg legacy legal legalised legalized legend
    leggings legislation legitimate legs leisure lemon lemonade lend length lenient lens
    lent lentil leprosy lesion less lesson let lethargic lethargy lets letter lettuce
    leukaemia leukemia level libation liberty libido library lice licence license lick
    lid lids lie lied lies life lifestyle lifetime lift ligament light lightheaded
    lightness lightning like likewise limb lime limit limitation limp line linen lining
    link lion lip lipped lips lipstick liquid lisp list listen lit literal literature
    litre little live liver living load loaf loan loaves local locate location lock
    lodger logic logical login logs loneliness lonely long look loop loose loosen
    looseness lord lorry lose losing loss lost lot lotion lots lottery loud loudness
    lousy love lover loving low lower lowest lows loyal lozenge luck luggage lump lunch
    lunchtime lung lusty luxury lychee lying lymph machine mackerel mad made magazine
    magic magnificent mail main maintain maintenance maisonette major majority make
    makeup making male malfunction malnourished malnutrition mammogram man manacle
    manage management mango manhunt mania manic manifestation manipulation manner
    mansion manual manufacture many map mapping maps marathon march margarine margin
    marijuana marine mark market marmalade marriage marry martial marvellous mash mask
    mass massage massive master match mate material maternal maternity math mating
    matrimony mats matter mattress mature maximum may maybe mayonnaise mayor me meal
    mealtime mean meander meant meanwhile measles measure measurement meat mechanic
    mechanical mechanise mechanism medal meddle media mediation medical medication
    medicinal medicine meditation medium meet melon melt member membership memorial
    memory men mend meninges meningitic menopausal menopause menses menstrual menstruate
    mental mention menu mere merge mess message met metadata metal method metre mhm mice
    micron midday middle midnight midrange midweek midwife might migrant migrate
    migration mild mile milestone militant military milk milkman milkshake mill
    milligram millilitre million millstone mimic mince mind mindful mine miner mineral
    mingle minibus minimise minimum mining minister minor minority minted minute miracle
    mirror miscarriage miscarry miserable misery miss missile mission mist mistake
    mistaken misunderstand mitten mix mixed mixing mixture mm moan mobile mobility mock
    mode model moderate moderation modern modest modification modify module moist
    moisture moisturise moisturizer molar mold mole mom moment moms monday money monitor
    monoglot month mood moodiness moon mop moping mopped mops moraine moral more morning
    mortgage mosque mosquito most mother motion motivate motivation motive motor mould
    mount mountain mountaineering mouse mouth mouthwash move movement movie moving mow
    much mucky mucous mucus mud muesli muffin mugs multiple multiply mum mumble mummy
    mumps mums murder muscle muscular museum mushroom music musical musician must
    mustard mutation mutter mutual my myalgic myself mystery myth nag nagging nags nah
    nail naked name naming nan nana nanny nanogram nap nape napkin nappy naps narration
    narrow nasal nastiness nasty nation national nationality native natural nature
    naturopath naughty nausea nauseous navel navy near nearby nearest neat nebuliser
    nebulizer necessarily necessary neck neckache necklace need needle needless negation
    negative neglect negotiate negotiation neighbor neighbour neighbourhood neither
    nephew nerve nervous nervousness nest net netball nets netting network neuropath
    neuropathic neutral never nevertheless new newborn newer newest news newspaper next
    nice nickname nicotine niece niggling night nightmare nighttime nine nineteen ninety
    ninth nipple nit nits no nobody nocturnal nod nodded node nods noise nomination none
    nonetheless nonsense nonsmoker noodle noon nope nor normal north nose nosebleed
    nosing nostril not notation note notebook nothing notice notification noting notion
    noun novel november now nowadays nowhere nuisance null numb numbest numbness
    numerous nurse nursery nut nutrition nutritional nutritious nuts oak oaks oath obese
    obesity object objection objective obligation oblige observation observe obsession
    obsessive obstacle obstruction obtain obvious occasion occasional occupation
    occupational occupy occur occurrence ocean october odd odds odor odour of off
    offence offend offer office official offset often oh oil oiliness oils oily ok okay
    old older oldest omen omission omit omitting on once one ones onion online only
    onset onto ooze oozing open operate operation operator ophthalmoscope opinion
    opportunity oppose opposite opposition oppression opt optician option optional opts
    or orange oration orator orchestra order ordinary organ organic organisation
    organise organization organize orgasm orientation origin original orphan osteopath
    other otherwise otoscope ought ounce our ours ourselves out outbreak outcome outdoor
    outer outfit outing outline output outright outside outstanding ovarian ovary
    ovation oven over overall overcome overdose overlap overnight overran override
    overseas oversleep overtime overweight overwhelm overwrite ovulate ovulation owe
    owed owes owing own owned owner ownership owns oxygen pace pacemaker pacing pack
    package packet pad padded paddle pads page paid pain painful painkiller painless
    paint pair palace palate palatine pale paleness paler palliation palliative pallor
    palm palpable palpably palpate palpitate pals pan pancake pancreas panel panic
    panicky pans pants papaya paper paperwork parachute paraesthesia paraglide parallel
    paralysed paralysis paralyzed paramedic parameter paranoia paranoid parasite parcel
    pardon parent parental paring park parliament parricide parse parsnip part partial
    participant participate participation particle particular partition partner
    partnership pass passage passenger passion passionate passive passport password past
    pasta pastry pat patch patent path pathway patience patient patio pats patted
    pattern pause pavement paving pay paying payload payment pays pea peace peaceful
    peach peak peanut pear peas peculiar peddle pee peeing peek peel peep peer pegs
    pelleting pelting pen penalty pencil pending penile penis penitence penned pens
    pension people pepper per perceive percent percentage perception perchance percuss
    percussion percussive perfect perfection perform performance perfume perhaps period
    permanence permanent permit permutation pernicious persecute persecution persist
    persistence persistent person personal personality perspective perspiration perspire
    persuade pertinence pessary pet petition petrol pets pharmacist phase phlegm phobia
    phone photo photocopy photograph phrase physical physio physiotherapist piano pick
    pickle picnic picture pie piece pierce pies pig pigs pilaster pilates pile piling
    pill pillow pilot pimple pin pinch pine pineapple pinging pink pinned pins pint pipe
    pipeline piping pistachio pitch pitted pity pizza placate place placeholder
    placement plague plain plait plan planet plant plantation plaque plaster plastic
    plate plateau platform play playback playground playtime plead pleasant please
    pleasure pleating plenty plod plodding plot plotting plug plum plumber plummet plump
    plus pneumonia pneumonic pneumonitis pocket poem poet poetry poignant point poison
    poke poking pole police policeman policewoman polio polish politburo polite
    political politician politics poll pollen pollster pollution polyp pond poo pooing
    pool poor pop popped pops popular population porridge port portable portion posing
    position positive possess possession possibility possible possibly post postage
    postcard postdate postman postpone postulate posture postwoman pot potato potential
    potion pots potted pound pour poverty powder power powerful practical practice
    practician practise practitioner praise prawn pray precaution precession precinct
    precious precipitate precipitation precise precision preclusion predicate predict
    prediction preeminence preen prefer preference pregnancy pregnant preliminary
    preloading preoccupation preparation prepare prescribe prescription presence present
    presentation preservation preserve preset preside president press pressure
    prestigious presume presumption pretend pretty prevalent prevent prevention
    preventive previous prevision price prick pride priest primary prime prince princess
    principal principle print prior priority prison privacy private privilege prize
    probability probable probably probate probation probe problem procedure proceed
    process procession proclamation produce product production productive profession
    professional professor profile profit profound profusion prognosis program programme
    progress prohibit prohibition project projection prolapse proliferation prolong
    prominence prominent promise promote promotion prompt pronate prong pronounce
    pronunciation proof propagation proper property proportion proposal propose
    proposition prorate prosecuted prosecution proselyte prospect prosthetic prostitute
    prostrate protect protection protective protein protest prototype proud prove
    provenance provide province provision provocation provoke prowl proxy prudent prune
    psychiatrist psychological psychologist psychotic pub public publication publicity
    publish pubs pudding puff puffiness puke puking pull pulsate pulse pump pumpkin
    punch punctual punish punishment pupil purchase pure purge purple purpose purse
    pursue pursuit pus push pustule put puts putting puzzle pyuria quake qualification
    qualify quality quantity quarrel quarter queasiness queasy queen queer query
    question questionnaire queue quick quickness quiet quilt quit quitting quiver quota
    quotation quote rabbit race racing racket radiate radiation radiator radical radio
    radiographer radiotherapy radish rage raging rags rail railway rain rainbow raincoat
    raise rake raking ramble rambutan ran random rang rank rant rapid raping rapture
    rare rash raspberry rat rate rather rating ratio ration rational rats rattle raw ray
    rays razor reach reachable react reaction read readable readiness readmission real
    realisation realise realistic reality realize reanimation reason reasonable
    reasonably reassurance reassure rebellion rebuild recall receipt receive recent
    reception receptionist recession recipe recital reckon recluse recognise recognition
    recognize recommend recommendation reconcile reconstruction record recover
    recreation recruit recruitment rectal rectum recur recurrence recurrent recurring
    recycle red reddish redness reduce reduction redundancy redundant reeding reel refer
    referee reference referral referring reflect reflection reflex reflux refraction
    refractory refresh refreshment refrigerator refugee refund refusal refuse regard
    regardless region regional register registrar registration registry regression
    regret regular regulate regulation rehearsal rehydrate rehydration reignite
    reincarnation reinfect reinfection reinvestigate reject rejection relapse relate
    relation relationship relative relax relaxation relay release relegation relevant
    reliable relief relieve religion religious reload relocation reluctant rely remain
    remark remarkable remedy remember remind remission remote removal remove rename
    render rendition renovation rent rental reopen repair repeat repeatable repetition
    replace replacement replay repletion replication reply report repository represent
    representation representative repress repression reproducible reproduction
    reputation request require requirement rescue research resemble resentment
    reservation reserve reset residence resident resign resignation resist resistance
    resistant resolution resolve resort resource respect respiration respond response
    responsibility responsible rest restart restate restaurant restless restlessness
    restoration restore restrict restriction result resume resurrection retail retain
    retaliation retch retention retina retinitis retire retirement retort retreat
    retribution retry return reunite reuse reveal revelation revelatory revenge reverse
    reversion review revise revision revoke revolution reward rewind rewrite rhythm rib
    ribbon ribcage ribs rice rich rickets rid ridden ridding riddle ride ridiculous
    riding rids right rigid rind ring ringworm rinse riot rip ripe ripped rips rise
    risen rising risk rival river road roar roast rob robbed robot robotics robs rock
    rode role roll rollback romantic roof room roommate root rope roping rose rosette
    rotate rotation rotten rough roughness round route routine row rows royal rub rubbed
    rubbish rubric rubs rude rug rugby rugs ruin rule ruler ruling rum rumble run rung
    runny runs runt runtime rupture rural rush rust sack sacred sacrifice sad sadly
    sadness safe safety sagged said sail sailor salad salary sale salesman salesperson
    saleswoman salmon salon salt salvation same sample sanction sand sandal sandwich
    sang sanitation sanitise sanitize sank sardine sat satin satisfaction satisfy
    saturation saturday sauce sausage save saving saw sawhorse sawing saws say saying
    says scab scabby scale scalp scan scanner scar scarce scarf scarred scatter scenario
    scene schedule schema scheme schizophrenia schizophrenic scholar school science
    scientific scissors scold scoop scope score scorn scowl scrape scratch scream screen
    screw script scroll scrotum scrub scrubbing scurvy sea seal seaman seamen sear
    search seas season seasonal seat seclusion second secondary secret secretary section
    sector secure security sedative seduction see seed seek seem seen seep sees segment
    seize select selection self selfish sell semantics semester send senile senior
    sensation sense sensible sensitise sensitivity sensitize sensuality sent sentence
    separate separation separator september septum sequence serialise series serious
    servant serve service sesame session set sets setting settle setup seven seventeen
    seventh seventy several severe severity sew sewing sews sex sexual shade shadow
    shake shaken shakiness shall shallow shame shampoo shape share sharp sharpness
    shattered shave she shed sheep sheet shelf shell shellfish shelter shelves sherry
    shes shift shin shingles ship shipped shirt shiver shock shoe shone shook shoot shop
    shopping shore short shortage shortness shot should shouldnt shout show showering
    shown shred shrink shrug shrunk shudder shuffle shut shutdown shy sibling sick
    sickness side sigh sight sign signal signalling signature significance significant
    silence silent silk silly silver similar simple simply simulation since sincere
    sincerity sing single sink sinus sinusoid sip sipped sips sister sit site sits
    sitting situation six sixteen sixth sixty size sizing skating skeleton skiing skill
    skin skinny skip skipped skirt skull sky slacken slap slate sled sleep sleepiness
    sleepless sleet sleeve slept slice slid slight slim sling slip slipped slippery slot
    slow slowness sluggish slur slurred small smallest smallpox smart smash smear smell
    smelly smile smite smoke smooth smoothie smoothness smuggle snack snake snappy
    snapshot sneak sneered sneeze sniff sniffle snooker snooze snore snot snotty snow
    snowboard snowsuit snuffle snuffly snuggle so soak soap soar sob sobbed sober sobs
    social socialise socialize society sock socket sofa soft soften softness soil sold
    soldier sole solid solution solve some somebody somehow someone something sometimes
    somewhat somewhere son song sons soon soothe soprano sore soreness sorry sort sought
    soul sound soup sour source south space spacious span spare spasm spawn speak
    special specialise specialist speciality species specific specifically specify
    specimen specious spectacle speculation speech speed spell spend spent spew spice
    spider spill spilt spin spinach spinal spinning spiral spirit spiritual spit
    spitting splash spleen splint split splitting spoil spoilt spoke spoken sponge
    spontaneous spoon sporran sport spot spotty spouse sprain spray spread spring sprint
    spun spurn spy squash squat squeak squeal squeeze squid squint stab stabbing stable
    stack staff stage stagger stagnation stain stair staircase stake stale stalk stammer
    stamp stance stand standard stanza star starch stark starred start startup
    starvation starve stash state statement static station stationary stationery
    statistic statue stay steadily steady steak steal steam steel steep steer stem
    stench stencil step stepbrother stepdad stepdaughter stepfather stepmother stepmum
    stepped stepsister stepson sterilisation sterilise stethoscope stevedore stew
    steward stewardess stick stiff stiffness still stimulate stimulation sting stint
    stipulation stir stirred stitch stock stockpile stoke stole stolen stoma stomach
    stomachache stone stood stool stoop stop stopped storage store stork storm stout
    straight straighten strain strait strange strap strata strategy straw strawberry
    stray streak stream street strength strengthen stress stressful stretch strewn
    striated strict stride strike string strip strode stroke stroll strong strongest
    struck structure struggle strut stubborn stuck student studio study stuff stumble
    stung stunned stunt stupid sturdy stutter stye style subject sublet submit suborn
    subscription subsequent subsidiary substance substantial substitute substitution
    subtle suburb succeed success successful succession successor such suck suction
    sudden suffer sufficient suffocate suffocation sugar suggest suggestion suicidal
    suicide suing suit suitable suitcase sum summary summation summer sums sun sunburn
    sunday sung sunk sunlight sunny suns sunscreen sunshine sunspot sunstroke super
    superior supermarket superscription superstition superstore supervise supervision
    supervisor supper supplement supplementary supplier support supportive suppose
    supposition suppository suppression sure surface surfing surgeon surgery surgical
    surprise surround survey surveyor survival survive suspect suspension suspicion
    suspicious suture swab swallow swam swap swapped swatted sway swears sweat
    sweatiness swede sweep sweet sweetcorn swell swept swim swing switch swivel swollen
    sword sworn swum swung sympathetic sympathy symptom sync syncopate synthesis syringe
    syrup system systematic systematise table tablespoon tablet tabs tabulate tackle
    tactical tag tagged tags tail tailor taint take takeaway taken taking tale talent
    talk tall tangle tank tap tape tapeworm taping tapped taps target tarnish tarry task
    taste tattoo taught taunt tax taxation taxi tea teach team tear tearful tearfulness
    tease teaspoon teatime technical technician technique technology teenage teeth
    telephone television tell temper temperature template temple temporarily temporary
    tempt temptation ten tenacious tenacity tenant tend tendency tenderness tendinitis
    tendon tenet tennis tense tension tent tenth term terminal termination terrible
    terribly terrific terrify terror test testicle testicular tetanus text texture than
    thank thankful that the theatre theft their them themselves then theory therapist
    therapy there therefore thermometer these they theyll theyre theyve thick thickness
    thief thigh thin thing think thinner thinness third thirst thirteen thirty this
    thorough those though thought thoughtful thousand thrash thread threadworm threat
    threaten three threshold threw thrill throat throb throbbing thrombolysis throttle
    through throughout throw thrown thrush thud thudding thumb thump thunder thursday
    thus tick ticket tickle tidy tie tied tier ties tight tighten tightness tile tiling
    till timber time timeline timeout timer timestamp timetable timing tin tingeing
    tingle tingly tinkle tinned tins tinsel tints tiny tip tipped tips tired tiredness
    tiring tissue title titrate titration to toast tobacco today toddle toe toenail toes
    toffee tofu together toggle toilet toiling token told tolerable tolerant tolerate
    toll tomato tomorrow ton tonality tone tong tongue tonic tonicity tonight toning
    tons tonsil tonsillectomy too took tool tooth toothache toothbrush toothpaste top
    topic topped topple tops torch tore torn tortoise toss total touch tough tour
    tourist tourniquet toward towel tower town toy toys trace track traction trade
    tradition traditional traffic tragedy tragic trail train trainee tramp trampoline
    transaction transcribe transcript transcription transfer transform transformation
    transfuse transfusion transition translate translation translator transmission
    transmit transparent transplant transport transportation trap trash trauma traumatic
    traumatise travel travelled tray treacle tread treadmill treasure treat treatment
    tree tremble tremendous trend trial triangle triathlon trick trickle tried trifle
    trigger trim trimmer trinity trip tripped troll tropical trouble troublesome
    trousers truck true truly trunk trust truth try trying tube tubercle tuberculous
    tubing tuesday tugging tuition tumble tummy tumor tumour tuna tune tuning tunnel
    tunnelling turkey turn turnip turpentine tutor twang tweak twelve twenty twice twin
    twinkle twist twitch two tying type typical typing tyre ugly uh ulcerated ulcerative
    ultimate ultrasound um umbrella unable unacceptable unanimous unavailable unaware
    unbearable unbounded uncertain uncertainty unchanged uncle uncomfortable uncommon
    unconscious unction undefined under undergo undergone underneath understand
    understandable understood undertake underwear underweight undies undo undoubtedly
    undress uneasy unemployed unemployment unexpected unfair unfamiliar unfit
    unfortunate unhappiness unhappy unhealthy unholy unification uniform union unique
    unit universal universe university unknown unless unlike unlucky unnecessary
    unpleasant unreadable unreasonable unrelated unsafe unsealing unslung unsteadiness
    unsteady unsure untidiest untidy untie until untouched untreated unusual unwell
    unwilling up update upgrade upheld upload upon upper upright upset upstairs upstate
    upward urban urethral urge urgency urgent urging urinary urinate urination urine us
    usable use used useful useless user username uses using usual utensil uterus vacancy
    vacant vacation vaccinate vaccine vacillate vacuum vagina vaginal vague vain valid
    validate validation validator validity valley valuable value valve van vanish vans
    vape vaping variable variant variation variety various vary vase vasectomy vast
    vegetable vegetarian vegetation vehicle vein vendor veneer venomous ventilation
    venture venue verbal verbatim verdict verification verify verruca version versus
    vertical very vessel vest vet vets vetted via vials vibing vibrate vibration vicious
    victim victory video view viewpoint village vinegar violation violence violent
    virtual virtue virus visible vision visit visitor visual visualisation vital vitamin
    vocabulary vocation vodka voice voiding volleyball volume voluntary volunteer vomit
    vote voting vulnerable vulva waddle wading wage waging wail waist wait waitress wake
    waking walk wall wallet walnut wander waning want war ward wardrobe warehouse
    warfare warm warmth warn warring wars wart was wash wasnt wasp waste watch water
    wave waving waxing way wayfaring ways we weak weaken weakness weal wealth wean
    weapon wear weather weaving web webbed webs website wed wedding wednesday wee weed
    weeing week weekday weekend weep weigh weight weightless weird welcome welder
    welfare well wellness welt went wept were werent west western wet wetness wets
    wetting weve whale what whatever wheat wheel wheelchair wheeze when whenever where
    whereas wherever whether which while whilst whimper whining whiplash whiskey whisky
    whisper whistle white whitewall whittle who whoever whole whom whoosh whos why wide
    widened widespread widow width wife wiggle wigs wild will win wince wind window
    windpipe wine wing wining wink winner wins winter wipe wiping wire wiring wisdom
    wise wish with withdraw withdrawal withdrawn within without witless witness wives
    wobble wobbly woke woken woman womb women won wonder wonderful wonky wont wood
    wooden wool woozy word wore work workflow workload workout workplace workspace world
    worldwide worm worn worry worse worsen worship worst worth worthless worthlessness
    worthwhile would wouldnt wound wrap wrapped wrestle wrinkle wrist wristwatch write
    written wrong wrote xray yard yawn yeah year yeast yell yellow yellowish yep yes
    yesterday yet yoga yoghurt yogurt you youd youll young youngster your yourself
    yourselves youth youve zap zero zinging zip zipped zips zone zoo zumba
    """.split()
)


def base_form(word: str) -> str:
    """The word with one regular ending removed ("started" -> "start")."""
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= _MIN_STEM:
            return word[: -len(ending)]
    return word


def with_base_forms(words: Iterable[str]) -> frozenset[str]:
    """What ``base_form`` of any form of these words is found in: each word and
    its own base, since "depends" folds to "depend" but "carried" and "carry" both
    to "carr"."""
    listed = frozenset(words)
    return listed | frozenset(base_form(word) for word in listed)


_FORMS: frozenset[str] = with_base_forms(ORDINARY_WORDS)


def is_ordinary_word(token: str) -> bool:
    """Whether ``token`` is a form of a listed word."""
    return base_form(fold_word(token)) in _FORMS
