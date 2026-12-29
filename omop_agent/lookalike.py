"""Values that read like a person's name or a long number of theirs, and columns of birth dates.

Counting people keeps a rare value out of sight, but not a name several patients share, or the number
of the nurse who saw them all. Such values are withheld however common they are, with the reason shown
beside the column; ``privacy.not_pii_columns`` releases a column where the rule is wrong (a column of
SNOMED codes, say). The rules are heuristic and know given names of some regions only, which is why a
person reviews what is sent.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Iterable, Literal

Look = Literal["name", "number"]
REASONS: dict[str, str] = {
    "name": "looks like a person's name",
    "number": "looks like a long identity or phone number",
}

LONG_NUMBER_DIGITS = 7  # national identity, register and phone numbers have at least this many
NAMES_MIN_VALUES = 5
NAMES_MIN_SHARE = 0.3  # the list knows a part of any region's names, so a part of the values settles it

# Common given names (and surnames used as such), lower case and without accents. Left out: words that
# are also places, months, illnesses or drugs ("victoria", "florence", "may").
_GIVEN = frozenset("""
aaron abigail abraham adam agnes agatha alan albert alex alexander alfred alice alison allan amanda amos amy
andrea andrew angela anita ann anna anne annette anthony antony arthur ashley barbara beatrice benard benedict
benjamin benson bernard bernice bertha beth betty beverly brenda brian bridget bruce bryan caleb carol caroline
caren catherine cecilia charity charles christine christopher clara clement collins cynthia cyrus damaris daniel
david deborah dennis derrick diana dickson dominic donald doreen dorcas doris dorothy douglas duncan edith edna
edward edwin eleanor elijah elisha elizabeth ellen emily emma emmanuel enock eric erick esther eunice evans eva
evelyn everlyne ezekiel faith felix fiona frances francis franklin fred frederick gabriel geoffrey george gerald
gertrude gideon gilbert gladys gloria godfrey gordon grace gregory hannah harriet harrison harry helen hellen henry
herbert hilda hillary hosea humphrey ian ibrahim irene isaac isaiah ismael jack jackline jackson jacob jacqueline
james jane janet jared jason jeffrey jemima jennifer jeremiah jessica jesse joan joel john johnson jonah jonathan
joseph josephine joshua josiah joy joyce judith julia juliana juliet julius justus karen kate katherine kelvin
kenneth kevin laban laura lawrence leah leonard lilian lillian linda linet lisa lloyd loice lucas lucy lydia
mackenzie magdalene margaret maria marion martha martin mary matthew maureen maurice melissa mercy meshack micah
michael michelle miriam monica morris moses mourine nancy naomi nathan nathaniel nelson nicholas nicole noah norah
norman oliver olivia oscar pamela patricia patrick paul pauline peninah peter phoebe philip phillip phyllis
priscilla rachael rachel raphael raymond rebecca regina reuben richard risper robert robinson roda roger ronald
rose roselyne rosemary roy ruth salome samson samuel sandra sarah scholastica selina sharon sheila shadrack silas
silvia simeon simon solomon sophia sophie stanley stella stephen steven susan sylvia tabitha teresa teresia terry
thomas timothy titus tobias valentine vera vincent violet virginia vivian walter wendy wesley wilfred william
willis wilson winfred winnie yvonne zachariah zachary zipporah
abdalla abdallah abdi abdirahman abdul abdulla abdullah abdullahi abubakar aden adan ahmed aisha aishatu ali amal
amina aminata anwar asha asma aziz bakari bashir binta bilal dahir farah faraja faridah fatima fatimah fatma fatou
fatoumata fatuma habiba halima hamid hamisi hamza hassan hawa hussein idris imran ismail jamal jamila jumanne kadija
karim khadija khadijah khalid khalifa layla leila mahmoud maimuna mamadou mariam mariama maryam mohamed mohammad
mohammed moussa mustafa mwanaisha nasra nasir omar osman ousmane rahma ramadhan rashid rehema sadia saida salim
salma samira sani shaban sharif suleiman sumaya umar yakubu yasmin yusuf zahra zainab zuhura zulekha
achieng adhiambo akelo akinyi akoth aluoch anyango apiyo atieno auma awino awuor kiprono kiptoo kipchoge kipkemboi
kiplagat kiprop kiprotich kirui koech langat rotich cheptoo chebet chepkemoi chepkoech chelagat cherono cheruiyot
jebet jepchirchir jepkemoi jepkosgei jeptoo jerop kimani kamau karanga kariuki kihara kinyanjui macharia maina
mbugua muchiri mugo muriithi muriuki murugi mutua mutuku mwangi mwende mwikali mutheu muthoni musyoka ndirangu ndung'u
ngugi nduta njenga njeri njoki njoroge nyambura nyawira nyokabi waceke wairimu waithera wambua wambui wambura wangari
wangeci wangui wanjala wanjiku wanjiru wanyama wanyonyi barasa nafula nakhumicha nanjala nekesa simiyu wafula wekesa
naliaka mutiso kyalo ndinda odhiambo ochieng okello okoth omondi onyango opiyo oduor odongo oloo otieno ouma owino
owuor were juma baraka bahati chausiku furaha imani jabali jumbe makena mosi mumbi neema nia pendo penda rajabu
sefu shukuru subira tatu tumaini wema zawadi zuberi
acen adong akello apio atim ayebare babirye byaruhanga kabugo kaggwa kakooza katusiime kato kayondo kirabo kizza
kyomuhendo lubega lutalo mugabe mugisha mukasa musoke mutebi muwanga nabirye nabukenya nakato nakanwagi nakayiza
nakimuli nakitto naluwooza nalubega namatovu namubiru namukasa namuli nankya nansubuga nantongo ssali ssebunya
ssempala tumusiime tumwesigye turyasingura wasswa mbabazi kyomugisha ainembabazi akankwasa habimana hakizimana
ishimwe iradukunda mukamana mutesi niyonzima nkurunziza nshimiyimana nyirahabimana umutoni uwase uwimana
abebe abeba almaz alemu bekele birhanu desta getachew girma haile kebede meseret mulugeta selam tadesse tesfaye tigist
tsegaye worku yohannes zerihun
adaeze adebayo adeola ade amaka babatunde bola chiamaka chidi chika chinedu chinwe chioma chukwu ebere efosa
emeka folake funmilayo ifeanyi ifeoma ikechukwu kelechi kemi ngozi nkechi nnamdi obinna oluwaseun oluwatobi olumide
onyekachi segun temitope tunde uche yetunde abena adwoa afua akosua akua ama ampofo boakye efua esi kofi kojo kwabena
kwadwo kwaku kwame kwasi yaa yaw aissatou awa cheikh coumba diallo ibrahima ndeye oumar seydou
bongani busisiwe lindiwe lerato mandla mpho nomsa nomvula nosipho palesa precious sibusiso sipho siyabonga tebogo thabo
thandeka thandi thandiwe themba thulani tshepo zanele zodwa blessing chipo farai kudzai nyasha rudo rufaro tafadzwa
tariro tatenda tendai tinashe banda chanda mulenga mutale mwansa nkonde phiri thoko chikondi chisomo dalitso kondwani
mavuto limbani
aarav aditi akash amit amita anand anil anita anjali arjun arun asha ashok deepa deepak devi divya ganesh gita hari
jyoti kamala kavita kiran krishna kumar lakshmi lalita mahesh manoj meena mohan mukesh naveen neha nisha pooja pradeep
prakash priya radha rahul raj rajesh rakesh ram ramesh rani ravi rekha rohit sandeep sangita sanjay santosh savita
seema shanti sharma sita sunil sunita suresh usha vijay vinod bibi begum khatun
alejandro ana andres antonio camila carlos carmen claudia diego elena enrique fernando francisco gabriela gonzalez
guadalupe hernandez isabel javier jorge jose juan juana lopez lucia luis luisa manuel marcos margarita mario marta
martinez miguel pablo pedro perez rafael ramirez ramon ricardo roberto rodriguez rosa sanchez santiago sofia teresa
adama alain amadou amelie antoine aurelie bernadette bertrand camille chantal claire claude clemence didier
dominique emile etienne fabrice francois francoise genevieve gerard guillaume henri jacques jean jeanne jerome julien
laurent luc madeleine marc marcel marguerite marie mathieu michel monique nathalie olivier pascal philippe pierre
sebastien serge sylvie therese thierry valerie veronique yves joao joaquim paulo celeste domingos graca
""".split())
# Common given names in Arabic script, as ``_arabic`` writes them. Left out: names that are also everyday or
# medical words (good, valid, cream, light, newborn, areola).
_GIVEN_ARABIC = frozenset("""
محمد احمد محمود مصطفي علي عمر عثمان حسن حسين ابراهيم اسماعيل يوسف موسي عيسي خالد طارق عبدالله عبدالرحمن عبدالعزيز
عبدالكريم عبدالقادر عبدالرحيم ادم بشير ياسر ياسين سعيد سعد سليمان داود هارون ادريس جعفر حمزه بلال زيد قاسم فيصل فهد سلطان
عصام هشام جمال معاويه مامون الطيب بابكر مبارك فاطمه عائشه خديجه مريم زينب اميره حليمه اسماء سعاد سميه ليلي رقيه امنه امينه
نفيسه حواء سلمي سميره نجلاء نجوي رحاب انتصار اشراق
""".split())
_ON = "على"  # the preposition "on", and one way to write the name Ali
_THING_ARABIC = re.compile(r"\b(مستشفي|مركز|عياده|قسم|مرض|التهاب|حمي|سرطان|قريه|مدينه|محليه|ولايه|مدرسه|شارع|حي|وحده)\b")
# A word that makes the value the name of a place, a service or an illness.
_THING = re.compile(
    r"\b(hospital|clinic|centre|center|health|dispensary|medical|medicine|nursing|maternity|mission|church|school|"
    r"college|university|institute|laborator(y|ies)|pharmacy|chemist|ward|unit|department|theatre|room|block|road|"
    r"street|avenue|estate|market|village|town|city|county|district|division|location|province|region|north|south|"
    r"east|west|upper|lower|lake|river|mount|island|company|ltd|limited|programme|program|project|group|team|"
    r"syndrome|disease|disorder|fever|cancer|carcinoma|sarcoma|lymphoma|leuk(a)?emia|infection|injury|fracture|pain|"
    r"palsy|ulcer|hernia|tumou?r|virus|test|count|culture|smear|screen|panel|antigen|antibody|bengal|stain|tablets?|"
    r"capsules?|syrup|injection|cream|drops|vaccine|sulphate|sulfate|chloride|acid|sodium|potassium|insulin|"
    r"st|saint|not|no|none|other|unknown|and|of|the|with|without|for|in|on|to|by|or|kwa|na|ya|wa)\b", re.I)
_TITLE = re.compile(r"^(dr|mr|mrs|ms|miss|prof|sr|sister|bro|rev|fr|pastor|nurse|hon|mzee|bwana|mama|bi)\b\.?\s+", re.I)
_WORD = re.compile(r"^[^\W\d_]([^\W\d_]|['’`-])*\.?$")
_DATE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}([ T].*)?$|\d:\d{2}")
_DECIMAL = re.compile(r"^[+-]?\d*\.\d+([eE][+-]?\d+)?$|^[+-]?\d+([.,]\d+)?[eE][+-]?\d+$")
_PLACE = re.compile(
    r"(^|_)(village|kijiji|town|city|ward|kata|district|wilaya|county|sub_?county|parish|region|mkoa|province|zone|"
    r"location|sub_?location|area|site|facility|hospital|clinic|health_cent(re|er)|department|unit|place|address)"
    r"(_?name)?$", re.I)
_BIRTH_DATE = re.compile(
    r"(^|_)(dob|d_o_b|dofb|bdate|b_date|birth_?day|birth_?date|birth_?dt|date_?(of_?)?birth|dt_?(of_?)?birth|"
    r"born(_?on)?|date_?born|tarehe_ya_kuzaliwa|kuzaliwa|date_?(de_?)?naissance|fecha_?(de_?)?nacimiento|"
    r"data_?(de_?)?nascimento)(_|$)", re.I)


def _snake(column: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "_", column)


def _plain(word: str) -> str:
    text = unicodedata.normalize("NFKD", word).encode("ascii", "ignore").decode()
    return text.lower().strip(".,'`-")


def _arabic(word: str) -> str:
    """An Arabic word without its vowel signs, with the letters that are often confused written one way."""
    text = "".join(c for c in unicodedata.normalize("NFKD", word) if not unicodedata.combining(c)).replace("\u0640", "")
    return text.translate(str.maketrans("ٱىة", "ايه"))


def _has_given_name(words: Iterable[str]) -> bool:
    words = list(words)
    if words[:1] == [_ON] and not "".join(words[1:2]).startswith("ال"):
        return True  # "Ali K...", not "on the ..."
    return any(_plain(w) in _GIVEN or any(p in _GIVEN for p in _plain(w).split("-"))
               or (_arabic(w) in _GIVEN_ARABIC and w != _ON) for w in words)


def _words(value: str) -> list[str]:
    """The words of a value, however they are joined (``zawadi.nyambura``), without a number beside them."""
    words = [w for w in re.split(r"[\s,;/_()]+|(?<=[^\W\d_])\.(?=[^\W\d_])", value) if w]
    names = [w for w in words if not w.isdigit()]
    return names if len(names) > 1 else words


def _thing(words: list[str]) -> bool:
    text = " ".join(words)
    return bool(_THING.search(text) or _THING_ARABIC.search(" ".join(map(_arabic, words))))


def _name(value: str) -> bool:
    titled = _TITLE.match(value)
    rest = value[titled.end():] if titled else value
    words = _words(rest)
    if not 1 <= len(words) <= 5 or _thing(words) or not all(_WORD.match(w) for w in words):
        return False
    if titled:
        return len(words) <= 4 and any(len(_plain(w)) > 1 for w in words)
    return len(words) >= 2 and _has_given_name(words)


def _long_number(value: str) -> bool:
    if _DATE.search(value) or _DECIMAL.match(value):
        return False
    digits = re.sub(r"\D", "", value)
    compact = re.sub(r"[\s().+/-]", "", value)
    if len(digits) < LONG_NUMBER_DIGITS or len(digits) < 0.6 * len(compact):
        return False
    if compact == digits and len(digits) == 8:  # 20230405
        try:
            return not 1900 <= date(int(digits[:4]), int(digits[4:6]), int(digits[6:])).year <= 2100
        except ValueError:
            return True
    return True


def looks_like(value: str) -> Look | None:
    """What a value reads like, if it is a person's name (two words or more, or after a title) or a
    long number."""
    value = " ".join(value.split())
    if _long_number(value):
        return "number"
    return "name" if _name(value) else None


def mostly_names(values: Iterable[str], places: bool = False) -> bool:
    """Whether enough of a column's (distinct) values hold a given name for all to be people's names.
    ``places``: a column of places, where one word alone ("Neema") says nothing about a person."""
    values = [" ".join(v.split()) for v in values if v and v.strip()]
    if len(values) < NAMES_MIN_VALUES:
        return False

    def named(v: str) -> bool:
        words = _words(_TITLE.sub("", v))
        if places:
            return _name(v)
        return (0 < len(words) <= 5 and not _thing(words) and all(_WORD.match(w) for w in words)
                and (_has_given_name(words) or _name(v)))

    return sum(map(named, values)) >= NAMES_MIN_SHARE * len(values)


def place_column(column: str) -> bool:
    """Whether a column's name says it holds places, which are often named with the words people are."""
    return bool(_PLACE.search(_snake(column)))


def birth_date_name(column: str) -> bool:
    """Whether a column's name says it holds dates of birth."""
    return bool(_BIRTH_DATE.search(_snake(column)))
