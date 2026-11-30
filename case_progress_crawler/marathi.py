"""How a case ended, from the portal's Marathi note of the disposing hearing.

Maharashtra's district commissions mostly write in Marathi. outcome() gives one of metrics.OUTCOMES' keys, or None
when the note does not say ("order passed, case closed"): a keyword pass, not a reading of the order.
"""

import html
import re
import unicodedata

DEVANAGARI_RE = re.compile("[\u0900-\u097f]")
LAST_WORDS = 700  # characters: a long note is a log of many days, and the end is what closed the case
_JUNK_RE = re.compile(r"(?is)<!--.*?-->|<(style|script|xml)\b[^>]*>.*?</\1>|<[^>]*>|/\*.*?\*/|\{[^{}]*\}|&nbsp;")
# joiners, and underscores typed inside a word
_INVISIBLE_RE = re.compile("[\u200c\u200d]|(?<=[\u0900-\u097f])_+(?=[\u0900-\u097f])")
_SPELLINGS = [("मंजुर", "मंजूर"), ("पुर्तता", "पूर्तता"), ("फीर्याद", "फिर्याद")]

# a complaint ("तक्रार", but not "तक्रारदार", the complainant), appeal, matter, execution petition ...
_COMPLAINT = r"(?:तक्रार(?!दार)|अपील|प्रकरण|दरखास्त|फिर्याद)"
_CASE = rf"(?:{_COMPLAINT}|अर्ज)"  # ... or any application

# compromise ("तडजोड", "समझोता"), unless it failed; the claim met; or the order complied with, which ends an execution
SETTLED = re.compile(r"(?:तडजोड|समझोता|सामोपचार)(?![^.।]{0,30}(?:झाली नाही|होऊ शकली नाही|न झाल))|"
                     r"मागणी\s+पूर्ण\s+झाल|आदेशाची\s+पूर्तता\s+(?:झाल|केल)|पूर्तता\s+झाले?ली\s+अस")
# taken back ("मागे घेणे", "काढून घेणे" -- but not an advocate's vakalatnama), or not to be pursued ("चालविणे नाही", said
# by the complainant, not only presumed by the commission)
WITHDRAWN = re.compile(rf"{_CASE}(?:(?!वकीलपत्र)[^.।]){{0,40}}?(?:मागे\s*घे|काढ(?:ून|ुन)\s*घे)|वि(?:थ)?ड्रॉ|"
                       r"(?:चालविणे|चालवणे|चालविणेचा|चालविणेचे|चालविणेची|चालवायचे|चालवू\s+इच्छ[िी]त)\s*(?:नाही|नसल)"
                       r"(?!\S*\s*असे\s*(?:समज|गृहीत|गृहित))")
PARTLY = re.compile(r"अंशत\s*[:ः]?\s*(?:मंजूर|मान्य)")
# sent to another commission, or given back to be filed in the right forum (not the sets of papers, or money, given back)
RETURNED = re.compile(rf"{_COMPLAINT}[^.।]{{0,80}}?(?:वर्ग\s*(?:कर|केल)|हस्तांतर|स्थानांतर|स्थलांतर)|"
                      r"(?:न्यायासन|न्यायालय)(?:(?!संच|रक्कम)[^.।]){0,70}?परत\s*(?:द्याव|कर|देण)")
# allowed: the word follows the complaint or appeal closely ("अर्ज मंजूर" alone is usually some interim application)
ALLOWED = re.compile(rf"{_COMPLAINT}ी?(?:\s*अर्ज)?(?:(?!बोर्ड|विलंब|स्थगिती|परवानगी|वकीलपत्र|मुदत|दुरुस्ती)[^.।,]){{0,25}}?(?<!ना)मंजूर")
_REJECT = r"(?:(?:नामंजूर|फेटाळ|खार[िी]ज|अमान्य)(?!\s*करण्याबाबत))"  # not a request that it be rejected
DISMISSED = re.compile(
    rf"{_CASE}[^.।]{{0,90}}?{_REJECT}|{_REJECT}\S*\s+(?:\S+\s+){{0,3}}?{_CASE}|{_COMPLAINT}(?:\s*अर्ज)?\s*रद्द|"
    r"तक्रार\s+दाखल\s+(?:करुन|करून)\s+घेण्यात\s+येत\s+नाही|"                # not admitted
    # no interest in pursuing it, taken as not pursued, dismissed in default
    r"स्वारस्य[^.।]{0,40}?(?:नाही|नसल)|चालव\S*\s+नाही\s+असे\s+(?:समज|गृहीत|गृहित)|डिसमिस\s*इन\s*डिफॉल्ट|ड[िी]आयडी")


def clean(text):
    """The words of a note: without HTML and Word's style rules, joiners, underscores typed inside words or extra
    space, common spellings made one."""
    text = unicodedata.normalize("NFC", html.unescape(_JUNK_RE.sub(" ", text or "")))
    text = re.sub(r"\s+", " ", _INVISIBLE_RE.sub("", text))
    for variant, usual in _SPELLINGS:
        text = text.replace(variant, usual)
    return text


def outcome(text):
    """'settled', 'withdrawn', 'allowed', 'returned' or 'dismissed' as the Marathi text says, else None. Settlement and
    withdrawal come first (the application to withdraw is itself "allowed"), then a partly allowed complaint; of a
    complaint said to be both allowed and rejected, the later statement counts."""
    text = clean(text)[-LAST_WORDS:]
    for found, rx in (("settled", SETTLED), ("withdrawn", WITHDRAWN), ("allowed", PARTLY), ("returned", RETURNED)):
        if rx.search(text):
            return found
    last = {name: max((m.end() for m in rx.finditer(text)), default=-1) for name, rx in (("allowed", ALLOWED), ("dismissed", DISMISSED))}
    best = max(last, key=last.get)
    return best if last[best] >= 0 else None

