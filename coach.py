"""
Garmin wielercoach 2027 - deterministische planner + LLM als schrijver.

Principe:
- Python beslist alles wat belasting betreft: fase, blokweek, weekbelasting (TSS),
  aantal kwaliteitssessies, rustdag, inhoud van de intervallen.
- Gemini schrijft enkel de begeleidende coachtekst en mag niets aan het schema wijzigen.
- De dagelijkse check kan een training enkel lichter maken, nooit zwaarder.
- Geheugen in state.json (wordt door de workflow terug in de repo gecommit).

Modi: week_schema | dag_check | seizoen_overzicht
"""
import os
import io
import json
import smtplib
import statistics
import traceback
import uuid
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.mime.base import MIMEBase
from email import encoders

# ---------------------------------------------------------------------------
# CONFIGURATIE
# ---------------------------------------------------------------------------
TZ = ZoneInfo("Europe/Brussels")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

GARMIN_EMAIL = os.environ.get("GARMIN_EMAIL")
GARMIN_WACHTWOORD = os.environ.get("GARMIN_WACHTWOORD")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash"
GMAIL_ADRES = os.environ.get("GMAIL_ADRES")
GMAIL_APP_WACHTWOORD = os.environ.get("GMAIL_APP_WACHTWOORD")
EMAIL_ONTVANGER = os.environ.get("EMAIL_ONTVANGER")

EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "manual")
SCHEDULE_CRON = (os.environ.get("SCHEDULE_CRON") or "").strip()
WEEK_CRON = "0 18 * * 0"
USER_FEEDBACK = (os.environ.get("USER_FEEDBACK") or "").strip()
FTP_OVERRIDE = (os.environ.get("FTP_OVERRIDE") or "").strip()

GEWICHT_KG = 72
FTP_FALLBACK = 312               # Garmin-waarde opgegeven op 21/12/2026
# Na ~8 weken blessure ligt de werkelijke FTP vermoedelijk lager (aanname, geen meting).
FTP_CORRECTIE = 0.90
FTP_CORRECTIE_TOT = date(2027, 1, 17)

SEIZOEN_START = date(2026, 12, 21)   # maandag, start herinstap na voetbreuk
RUSTDAG = 2                          # 0 = maandag ... 2 = woensdag
MAX_WEEKDAG_MIN = 90                 # duurritten op weekdagen; lange ritten in het weekend

# Fases: (naam, start, einde, ramp CTL/week, max kwaliteit, krachtsessies, max uren/week, lange rit max min)
FASES = [
    ("Herinstap",     date(2026, 12, 21), date(2027, 1, 17), 3.0, 1, 2, 8,  150),
    ("Basis",         date(2027, 1, 18),  date(2027, 2, 14), 5.0, 2, 2, 11, 210),
    ("Opbouw 1",      date(2027, 2, 15),  date(2027, 3, 14), 5.0, 2, 2, 12, 240),
    ("Opbouw 2",      date(2027, 3, 15),  date(2027, 4, 11), 4.0, 2, 1, 12, 240),
    ("Vroeg seizoen", date(2027, 4, 12),  date(2027, 5, 16), 2.0, 2, 1, 12, 240),
    ("Piekopbouw",    date(2027, 5, 17),  date(2027, 5, 30), 2.0, 2, 1, 12, 240),
    ("Piek",          date(2027, 5, 31),  date(2027, 6, 30), 0.0, 2, 1, 11, 210),
    ("Onderhoud",     date(2027, 7, 1),   date(2027, 9, 15), 0.5, 2, 1, 11, 210),
    ("Overgang",      date(2027, 9, 16),  date(2027, 10, 31), -2.0, 0, 1, 6, 120),
]

# FTP-tests: zaterdag van een herstelweek (fris, maar niet getaperd)
FTP_TESTS = [date(2027, 1, 16), date(2027, 3, 13), date(2027, 5, 8)]

# Koersen: vul aan zodra gekend. prioriteit A/B/C.
KOERSEN = [
    {"date": "2027-04-11", "name": "Eerste koers (datum te bevestigen)", "priority": "C"},
]

ROL_GEWICHT = {"rust": 0, "herstel": 0.5, "z2": 1.0, "lang": 2.0, "q1": 1.3, "q2": 1.3,
               "openers": 0.6, "test": 1.0, "koers": 0}
TSS_PER_UUR = {"herstel": 30, "z2": 42, "lang": 46, "q1": 65, "q2": 65, "openers": 45, "test": 75}
DUUR_GRENS = {"herstel": (30, 60), "z2": (45, MAX_WEEKDAG_MIN), "q1": (60, 100), "q2": (60, 100),
              "openers": (45, 60), "test": (60, 75)}
KOERS_TSS = {"A": 130, "B": 115, "C": 100}
DAGEN = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
FIETS_TYPES = ("cycling", "biking", "ride", "virtual", "indoor_cycling", "road", "gravel", "mountain")


# ---------------------------------------------------------------------------
# STATE
# ---------------------------------------------------------------------------
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"plannen": {}, "dagchecks": {}, "ftp_manueel": None}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# GARMIN
# ---------------------------------------------------------------------------
def garmin_client():
    from garminconnect import Garmin
    tokenstore = os.path.expanduser("~/.garminconnect")
    try:
        g = Garmin()
        g.login(tokenstore)
        return g
    except Exception:
        g = Garmin(GARMIN_EMAIL, GARMIN_WACHTWOORD)
        g.login()
        try:
            g.garth.dump(tokenstore)
        except Exception:
            pass
        return g


def fetch_garmin(today):
    """Activiteiten (180 dagen), rusthartslag en slaapscore (21 dagen) en FTP."""
    if DRY_RUN:
        return fake_data(today)
    g = garmin_client()
    start = today - timedelta(days=180)
    acts = g.get_activities_by_date(start.isoformat(), today.isoformat()) or []
    rhr, sleep = {}, {}
    for i in range(21):
        d = (today - timedelta(days=i)).isoformat()
        try:
            s = g.get_stats(d) or {}
            if s.get("restingHeartRate"):
                rhr[d] = s["restingHeartRate"]
        except Exception:
            pass
        try:
            sl = g.get_sleep_data(d) or {}
            v = (((sl.get("dailySleepDTO") or {}).get("sleepScores") or {}).get("overall") or {}).get("value")
            if v:
                sleep[d] = v
        except Exception:
            pass
    ftp = None
    try:
        prof = g.get_user_profile() or {}
        ud = prof.get("userData") or prof
        ftp = ud.get("functionalThresholdPower")
    except Exception:
        pass
    print(f"Garmin: {len(acts)} activiteiten, {len(rhr)} dagen rusthartslag, {len(sleep)} dagen slaap, FTP {ftp}")
    return acts, rhr, sleep, ftp


def fake_data(today):
    """Synthetische data voor DRY_RUN-tests."""
    import random
    random.seed(3)
    acts = []
    for i in range(1, 14):
        d = today - timedelta(days=i)
        if d.weekday() == RUSTDAG:
            continue
        acts.append({"startTimeLocal": f"{d.isoformat()} 10:00:00", "duration": 3600 * random.uniform(0.75, 1.25),
                     "activityType": {"typeKey": "road_biking"}, "normPower": random.uniform(175, 200)})
    rhr = {(today - timedelta(days=i)).isoformat(): 48 + (6 if i == 0 else random.randint(-1, 1)) for i in range(21)}
    sleep = {(today - timedelta(days=i)).isoformat(): random.randint(62, 85) for i in range(21)}
    return acts, rhr, sleep, 312


# ---------------------------------------------------------------------------
# BELASTINGSMODEL
# ---------------------------------------------------------------------------
def effectieve_ftp(today, garmin_ftp, state):
    if FTP_OVERRIDE.isdigit():
        state["ftp_manueel"] = {"waarde": int(FTP_OVERRIDE), "datum": today.isoformat()}
    m = state.get("ftp_manueel")
    if m:
        return m["waarde"], f"manueel ingegeven op {m['datum']}"
    basis = int(garmin_ftp or FTP_FALLBACK)
    if today <= FTP_CORRECTIE_TOT:
        return round(basis * FTP_CORRECTIE), f"Garmin {basis} W x {FTP_CORRECTIE} (correctie na blessure, aanname)"
    return basis, f"Garmin {basis} W"


def activity_tss(a, ftp):
    dur_h = (a.get("duration") or 0) / 3600
    t = ((a.get("activityType") or {}).get("typeKey") or "").lower()
    np_ = a.get("normPower") or a.get("normalizedPower")
    if any(k in t for k in FIETS_TYPES):
        if np_ and ftp:                       # eigen berekening met dezelfde FTP als de zones
            IF = np_ / ftp
            return dur_h * IF * IF * 100
        if a.get("trainingStressScore"):
            return float(a["trainingStressScore"])
        return dur_h * 50                     # schatting zonder vermogen
    if "strength" in t:
        return dur_h * 25
    if "run" in t:
        return dur_h * 60
    return dur_h * 30


def daily_tss(acts, ftp):
    out = {}
    for a in acts:
        d = (a.get("startTimeLocal") or "")[:10]
        if d:
            out[d] = out.get(d, 0) + activity_tss(a, ftp)
    return out


def pmc(tss_by_day, start, end):
    """CTL (42d), ATL (7d), TSB ('s ochtends) per dag."""
    ctl = atl = 0.0
    rows = []
    d = start
    while d <= end:
        t = tss_by_day.get(d.isoformat(), 0)
        tsb = ctl - atl
        ctl += (t - ctl) / 42
        atl += (t - atl) / 7
        rows.append({"date": d.isoformat(), "tss": t, "ctl": ctl, "atl": atl, "tsb": tsb})
        d += timedelta(days=1)
    return rows


def fase_voor(d):
    for f in FASES:
        if f[1] <= d <= f[2]:
            return f
    return FASES[-1]


def is_herstelweek(monday):
    return ((monday - SEIZOEN_START).days // 7) % 4 == 3


def koersen_in_week(monday):
    out = []
    for k in KOERSEN:
        d = date.fromisoformat(k["date"])
        if monday <= d <= monday + timedelta(days=6):
            out.append({**k, "d": d})
    return out


# ---------------------------------------------------------------------------
# TRAININGSBIBLIOTHEEK (deterministisch, progressie per blokweek)
# ---------------------------------------------------------------------------
def w(ftp, lo, hi):
    return f"{round(ftp * lo)}-{round(ftp * hi)} W"


def kwaliteit(fase, slot, blokweek, ftp, herstel):
    p = min(blokweek, 2)
    if herstel:
        return ("Korte prikkels", f"Z2 met 3x 3' @ {w(ftp, .88, .92)} (5' rustig ertussen). Fris eindigen.")
    if fase == "Herinstap":
        sets = ["3x8'", "3x10'", "2x15'"][p]
        return ("Tempo", f"Opwarmen 15', {sets} @ {w(ftp, .80, .85)}, 5' rustig ertussen, cadans 85-95. Stop bij voetklachten.")
    if fase == "Basis":
        if slot == "q1":
            sets = ["3x10'", "3x12'", "3x15'"][p]
            return ("Sweet spot", f"Opwarmen 15', {sets} @ {w(ftp, .88, .93)}, 5' rustig ertussen.")
        sets = ["4x6'", "5x6'", "4x8'"][p]
        return ("Kracht-duur + sprints", f"{sets} @ {w(ftp, .80, .85)} op 60-70 rpm, daarna 6x 10\" sprint uit lage snelheid, 3' herstel.")
    if fase == "Opbouw 1":
        if slot == "q1":
            sets = ["3x10'", "4x10'", "3x15'"][p]
            return ("Drempel", f"Opwarmen 15', {sets} @ {w(ftp, .95, 1.00)}, 5' rustig ertussen.")
        sets = ["5x3'", "6x3'", "5x4'"][p]
        return ("VO2max", f"Opwarmen 20', {sets} @ {w(ftp, 1.10, 1.18)}, herstel even lang als inspanning.")
    if fase in ("Opbouw 2", "Piekopbouw"):
        if slot == "q1":
            reps = ["2x 8", "3x 8", "3x 10"][p]
            return ("30/30", f"Opwarmen 20', {reps}x 30\" @ {w(ftp, 1.25, 1.35)} / 30\" @ {w(ftp, .50, .55)}, 5' tussen de sets.")
        sets = ["3", "4", "4"][p]
        return ("Criterium-simulatie", f"{sets}x 8' over-under (1' @ {w(ftp, 1.05, 1.10)} / 1' @ {w(ftp, .88, .92)}) met elke 2' een 8\"-acceleratie. 5' rustig ertussen.")
    if fase in ("Vroeg seizoen", "Piek", "Onderhoud"):
        if slot == "q1":
            return ("VO2max kort", f"Opwarmen 20', 2x (8x 40\" @ {w(ftp, 1.20, 1.30)} / 20\" rustig), daarna 4x 12\" sprint.")
        return ("Koershardheid", f"3x 10' met 6 versnellingen van 15\" boven {round(ftp * 1.5)} W, tussendoor @ {w(ftp, .85, .90)}.")
    return ("Vrij rijden", "Rustig, zonder structuur.")


def kracht(fase, herstel):
    if fase == "Herinstap":
        return ("Kracht (voetvriendelijk)", "Glute bridge, Romanian deadlift licht, core (plank, dead bug), bovenlichaam. 2-3 sets x 10-12. "
                "Geen sprongen of zware belasting op de voorvoet zonder akkoord van je kinesist.")
    if herstel:
        return ("Kracht licht", "1 set minder dan normaal, zelfde oefeningen, niet tot falen.")
    if fase in ("Basis", "Opbouw 1"):
        return ("Kracht", "Squat of leg press, Romanian deadlift, Bulgarian split squat, core. 3-4 sets x 6-8, progressief.")
    return ("Kracht onderhoud", "Squat/deadlift 2-3 sets x 4-5 zwaar, explosief omhoog, plus core. Max 30'.")


# ---------------------------------------------------------------------------
# WEEKPLANNER
# ---------------------------------------------------------------------------
def plan_week(monday, pmc_rows, tss_by_day, ftp, state):
    naam, _, _, ramp, max_q, n_kracht, max_uren, lang_max = fase_voor(monday)
    herstel = is_herstelweek(monday)
    blokweek = ((monday - SEIZOEN_START).days // 7) % 4
    redenen = []

    row = next((r for r in pmc_rows if r["date"] == monday.isoformat()), pmc_rows[-1])
    ctl, tsb = row["ctl"], row["tsb"]
    weeksom = lambda n: sum(tss_by_day.get((monday - timedelta(days=7 * n + i)).isoformat(), 0) for i in range(1, 8))
    vorige = weeksom(0)
    referentie = max(weeksom(0), weeksom(1), weeksom(2))   # zwaarste van de laatste 3 weken
    vorig_plan = state["plannen"].get((monday - timedelta(days=7)).isoformat())

    # Vermoeidheidsbewaking (relatief: bij lage fitheid is negatieve TSB normaal)
    grens_geen_opbouw = -max(25, 0.5 * ctl)
    grens_herstel = -max(35, 0.7 * ctl)
    vasthouden = False
    if tsb < grens_herstel:
        herstel = True
        redenen.append(f"TSB {tsb:.0f} < {grens_herstel:.0f}: extra herstelweek")
    elif tsb < grens_geen_opbouw and ramp > 0:
        vasthouden = True
        redenen.append(f"TSB {tsb:.0f} < {grens_geen_opbouw:.0f}: belasting van vorige week aanhouden, geen opbouw")
    if vorig_plan and vorige > vorig_plan["doel_tss"] * 1.15:
        vasthouden = True
        redenen.append(f"vorige week {vorige:.0f} TSS gereden vs {vorig_plan['doel_tss']} gepland: geen opbouw")
    dagchecks = [v for k, v in state.get("dagchecks", {}).items()
                 if monday - timedelta(days=7) <= date.fromisoformat(k) < monday]
    if sum(1 for c in dagchecks if c.get("niveau", 0) >= 1) >= 3:
        vasthouden = True
        redenen.append("3 of meer dagen met verminderde readiness vorige week: geen opbouw")

    if herstel:
        doel = 0.6 * referentie if referentie > 0 else 7 * ctl * 0.6
        redenen.append("herstelweek: 60% van de zwaarste recente week (ritme 3 opbouw + 1 herstel)")
    else:
        doel = 7 * (ctl + 6 * ramp)
        if referentie > 0:
            doel = min(doel, referentie * 1.12 + 30)   # max ~10-15% stijging t.o.v. de zwaarste recente week
        if vasthouden and vorige > 0:
            plan_vorig = vorig_plan["doel_tss"] if vorig_plan else vorige
            doel = min(doel, plan_vorig, vorige)
    doel = round(max(min(doel, max_uren * 50), 150))

    n_q = 1 if naam == "Herinstap" else max_q
    if herstel:
        n_q = min(n_q, 1)

    # Woensdag vaste rustdag; kwaliteit dinsdag en donderdag met de rustdag ertussen
    rollen = {0: "z2", 1: "z2", 2: "rust", 3: "z2", 4: "herstel", 5: "lang", 6: "z2"}
    if n_q >= 1:
        rollen[1] = "q1"
    if n_q >= 2:
        rollen[3] = "q2"

    koersen = koersen_in_week(monday)
    taper = 1.0
    for k in koersen:
        wd = k["d"].weekday()
        rollen[wd] = "koers"
        if wd >= 1:
            rollen[wd - 1] = "openers"
        if wd <= 5 and rollen[wd + 1] != "koers":
            rollen[wd + 1] = "herstel"
        if rollen.get(3) == "q2" and wd >= 4:
            rollen[3] = "z2"              # koers telt als 2de kwaliteitssessie
        if k["priority"] == "A":
            taper = 0.7
            redenen.append(f"A-koers {k['name']}: taper (volume -30%, intensiteit behouden)")
    for t in FTP_TESTS:
        if monday <= t <= monday + timedelta(days=6) and rollen[t.weekday()] != "koers":
            rollen[t.weekday()] = "test"

    doel = round(doel * taper)
    vast = sum(KOERS_TSS[k["priority"]] for k in koersen)
    gewichten = {d: (1.4 if (r == "lang" and naam == "Herinstap") else ROL_GEWICHT[r]) for d, r in rollen.items()}
    eenheid = max(doel - vast, 0) / max(sum(gewichten.values()), 0.1)

    kr_dagen = [1] if herstel else [1, 4][:n_kracht]
    dagen, totaal = [], 0
    for d in range(7):
        dag = monday + timedelta(days=d)
        r = rollen[d]
        s = {"datum": dag.isoformat(), "dag": DAGEN[d], "rol": r, "titel": "", "inhoud": "", "duur_min": 0, "tss": 0}
        if r == "rust":
            s.update(titel="Rustdag", inhoud="Volledige rust. Wandelen of mobiliteit mag.")
        elif r == "koers":
            k = next(k for k in koersen if k["d"] == dag)
            s.update(titel=f"Koers ({k['priority']}): {k['name']}", inhoud="Opwarmen 20-30' met 3 korte versnellingen.",
                     duur_min=120, tss=KOERS_TSS[k["priority"]])
        else:
            lo, hi = (90, lang_max) if r == "lang" else DUUR_GRENS[r]
            duur = int(min(max(eenheid * gewichten[d] / TSS_PER_UUR[r] * 60, lo), hi) // 5 * 5)
            s["duur_min"] = duur
            s["tss"] = round(duur / 60 * TSS_PER_UUR[r])
            if r in ("q1", "q2"):
                t, inh = kwaliteit(naam, r, blokweek, ftp, herstel)
                s.update(titel=t, inhoud=inh)
            elif r == "z2":
                s.update(titel="Duur Z2", inhoud=f"Rustig @ {w(ftp, .60, .72)}, cadans 85-95." +
                         (" Laatste 20': 4x 8\" sprint." if naam in ("Basis", "Opbouw 1") and not herstel else ""))
            elif r == "lang":
                s.update(titel="Lange duurrit", inhoud=f"@ {w(ftp, .62, .75)}. Eten vanaf het eerste uur (60-80 g koolhydraten/uur)." +
                         (" Laatste uur 3x 10' @ " + w(ftp, .85, .90) + "." if naam in ("Opbouw 1", "Opbouw 2", "Piekopbouw") and not herstel else ""))
            elif r == "herstel":
                s.update(titel="Herstelrit", inhoud=f"Zeer rustig @ < {round(ftp * .55)} W. Mag ook rust zijn bij twijfel.")
            elif r == "openers":
                s.update(titel="Openers", inhoud=f"45-60' rustig met 3x 1' @ {w(ftp, 1.0, 1.05)} en 3x 10\" sprint.")
            elif r == "test":
                s.update(titel="FTP-test", inhoud="Opwarmen 20' met 3x 1' versnelling, 5' all-out, 10' rustig, 20' all-out gelijkmatig. "
                         "FTP = 95% van 20'. Alleen als je fris bent; vul de nieuwe FTP daarna in bij 'ftp' in de workflow.")
        if d in kr_dagen and r not in ("koers", "openers", "test", "rust"):
            kt, ki = kracht(naam, herstel)
            s["kracht"] = {"titel": kt, "inhoud": ki}
        totaal += s["tss"]
        dagen.append(s)

    # minimale duur kan het weekdoel overschrijden: zet dan duurdagen om naar herstel/rust
    for d in (6, 0, 4, 6, 0):
        if totaal <= doel * 1.10:
            break
        s = dagen[d]
        if s["rol"] == "z2":
            totaal -= s["tss"]
            s.update(rol="herstel", titel="Herstelrit", inhoud=f"Zeer rustig @ < {round(ftp * .55)} W.", duur_min=30, tss=15)
            totaal += 15
        elif s["rol"] == "herstel":
            totaal -= s["tss"]
            s.update(rol="rust", titel="Rustdag", inhoud="Volledige rust.", duur_min=0, tss=0)
            s.pop("kracht", None)

    return {"maandag": monday.isoformat(), "fase": naam, "blokweek": blokweek + 1, "herstelweek": herstel,
            "ctl_start": round(ctl, 1), "tsb_start": round(tsb, 1), "vorige_week_tss": round(vorige),
            "doel_tss": doel, "gepland_tss": totaal, "gepland_uren": round(sum(s["duur_min"] for s in dagen) / 60, 1),
            "ftp": ftp, "redenen": redenen, "dagen": dagen}


# ---------------------------------------------------------------------------
# DAGELIJKSE CHECK (kan enkel verlichten)
# ---------------------------------------------------------------------------
def readiness(today, rhr, sleep, tsb, ctl, feedback):
    punten, redenen = 0, []
    base = [v for k, v in rhr.items() if k != today.isoformat()]
    if today.isoformat() in rhr and len(base) >= 5:
        med = statistics.median(base)
        delta = rhr[today.isoformat()] - med
        if delta >= 8:
            punten += 2; redenen.append(f"rusthartslag {rhr[today.isoformat()]} (+{delta:.0f} t.o.v. mediaan {med:.0f})")
        elif delta >= 5:
            punten += 1; redenen.append(f"rusthartslag {rhr[today.isoformat()]} (+{delta:.0f} t.o.v. mediaan {med:.0f})")
    s = sleep.get(today.isoformat())
    if s is not None:
        if s < 45:
            punten += 2; redenen.append(f"slaapscore {s}")
        elif s < 60:
            punten += 1; redenen.append(f"slaapscore {s}")
    if tsb < -max(35, 0.7 * ctl):
        punten += 2; redenen.append(f"TSB {tsb:.0f}")
    elif tsb < -max(25, 0.5 * ctl):
        punten += 1; redenen.append(f"TSB {tsb:.0f}")
    fb = feedback.lower()
    if any(k in fb for k in ("ziek", "koorts", "pijn", "voet", "blessure")):
        punten += 3; redenen.append(f"feedback: '{feedback}'")
    elif any(k in fb for k in ("moe", "zware benen", "slecht geslapen", "plat")):
        punten += 2; redenen.append(f"feedback: '{feedback}'")
    niveau = 0 if punten <= 1 else (1 if punten <= 3 else 2)
    return niveau, punten, redenen


def pas_dag_aan(sessie, niveau, feedback):
    s = dict(sessie)
    fb = feedback.lower()
    if niveau == 0 or s["rol"] == "rust":
        return s, "Training zoals gepland."
    if any(k in fb for k in ("ziek", "koorts")):
        s.update(rol="rust", titel="Rustdag (aangepast)", inhoud="Niet trainen bij ziekte of koorts.", duur_min=0, tss=0)
        s.pop("kracht", None)
        return s, "Omgezet naar rust wegens ziekte."
    if "voet" in fb or "pijn" in fb:
        s.update(rol="rust", titel="Rustdag (aangepast)", inhoud="Rust. Blijft de pijn, contacteer je kinesist of arts.", duur_min=0, tss=0)
        s.pop("kracht", None)
        return s, "Omgezet naar rust wegens pijn."
    if niveau == 1:
        if s["rol"] in ("q1", "q2", "test"):
            s.update(rol="z2", titel="Duur Z2 (aangepast)", inhoud="Intensiteit geschrapt, rustig rijden.", duur_min=60, tss=42)
            return s, "Kwaliteit vervangen door rustige duur. Niet inhalen later in de week."
        if s["rol"] == "lang":
            duur = int(s["duur_min"] * 0.7 // 5 * 5)
            s.update(titel="Lange duurrit (ingekort)", duur_min=duur, tss=round(duur / 60 * 46))
            return s, "Lange rit met 30% ingekort."
        return s, "Training zoals gepland, maar hou het echt rustig."
    if s["rol"] == "koers":
        return s, "Readiness laag. Koers enkel rijden als je je goed voelt na de opwarming."
    s.update(rol="herstel", titel="Herstel (aangepast)", inhoud="30-45' zeer rustig of volledige rust.", duur_min=40, tss=20)
    s.pop("kracht", None)
    return s, "Omgezet naar herstel. Niet inhalen."


# ---------------------------------------------------------------------------
# GEMINI: enkel tekst, geen beslissingen
# ---------------------------------------------------------------------------
def coach_tekst(opdracht, data):
    if not GEMINI_API_KEY or DRY_RUN:
        return ""
    try:
        from google import genai
        client = genai.Client(api_key=GEMINI_API_KEY)
        prompt = (
            "Je bent een ervaren wielercoach. Schrijf in het Nederlands, nuchter en menselijk, geen emoji, "
            "geen peptalk, maximaal 150 woorden. Het schema hieronder is DEFINITIEF en berekend door een "
            "belastingsmodel. Je mag geen trainingen, duur, wattages of intensiteit toevoegen, wijzigen of "
            "voorstellen. Noem geen getallen die niet in de data staan. Leg uit waarom de week/dag er zo "
            "uitziet en waar de renner op moet letten. Context: renner herstelt van een voetbreuk, eerste "
            "koers in april, piek in juni, criteriumrenner.\n\n"
            f"Opdracht: {opdracht}\n\nData:\n{json.dumps(data, ensure_ascii=False, default=str)}"
        )
        r = client.models.generate_content(model=GEMINI_MODEL, contents=prompt)
        return (r.text or "").strip()
    except Exception as e:
        print("Gemini niet beschikbaar:", e)
        return ""


# ---------------------------------------------------------------------------
# VISUALS + KALENDER
# ---------------------------------------------------------------------------
def grafiek(pmc_rows, plan=None, weken_hist=None):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    rows = pmc_rows[-120:]
    x = [date.fromisoformat(r["date"]) for r in rows]
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(9, 6.5), gridspec_kw={"height_ratios": [3, 2]})
    a1.plot(x, [r["ctl"] for r in rows], label="Fitheid (CTL)", color="#1f5fa8", lw=2)
    a1.plot(x, [r["atl"] for r in rows], label="Vermoeidheid (ATL)", color="#d1495b", lw=1.2)
    a1.bar(x, [r["tsb"] for r in rows], label="Vorm (TSB)", color=["#2a9d8f" if r["tsb"] >= 0 else "#e9a23b" for r in rows], alpha=.35)
    if plan:
        proj = [r for r in rows if r["date"] >= plan["maandag"]]
        if proj:
            a1.plot([date.fromisoformat(r["date"]) for r in proj], [r["ctl"] for r in proj], "--", color="#0b2e59", lw=2, label="CTL met weekplan")
    a1.set_title("Belasting en herstel (laatste 120 dagen)")
    a1.legend(loc="upper left", fontsize=8)
    a1.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m"))
    if weken_hist:
        a2.bar([w_[0][5:] for w_ in weken_hist], [w_[1] for w_ in weken_hist], color="#8aa9c9", label="gereden")
        if plan:
            a2.bar([plan["maandag"][5:]], [plan["gepland_tss"]], color="#1f5fa8", label="gepland")
        a2.set_title("TSS per week")
        a2.tick_params(axis="x", labelsize=7, rotation=45)
        a2.legend(fontsize=8)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110)
    plt.close(fig)
    return buf.getvalue()


def seizoen_grafiek():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(9, 2.6))
    kleuren = ["#bcd4e6", "#8aa9c9", "#5b84b1", "#2f5d8a", "#f4a261", "#e76f51", "#d1495b", "#2a9d8f", "#cccccc"]
    for i, f in enumerate(FASES):
        ax.barh(0, (f[2] - f[1]).days + 1, left=f[1].toordinal(), color=kleuren[i], edgecolor="white")
        ax.text(f[1].toordinal() + (f[2] - f[1]).days / 2, 0, f[0], ha="center", va="center", fontsize=7,
                rotation=90 if (f[2] - f[1]).days < 25 else 0)
    for k in KOERSEN:
        ax.plot(date.fromisoformat(k["date"]).toordinal(), 0.5, "v", color="black")
    for t in FTP_TESTS:
        ax.plot(t.toordinal(), -0.5, "^", color="#555")
    ticks = [date(2026, 12, 1)] + [date(2027, m, 1) for m in range(1, 11)]
    ax.set_xticks([t.toordinal() for t in ticks], [t.strftime("%b") for t in ticks], fontsize=8)
    ax.set_yticks([])
    ax.set_title("Seizoensplan 2027  (v = koers, ^ = FTP-test)")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110)
    plt.close(fig)
    return buf.getvalue()


def ics(plan):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//wielercoach//NL"]
    stamp = datetime.now(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
    for s in plan["dagen"]:
        if s["rol"] == "rust":
            continue
        oms = s["inhoud"] + (f" | {s['kracht']['titel']}: {s['kracht']['inhoud']}" if s.get("kracht") else "")
        oms = oms.replace(",", "\\,").replace(";", "\\;")
        lines += ["BEGIN:VEVENT", f"UID:{uuid.uuid5(uuid.NAMESPACE_DNS, s['datum'] + 'coach')}@wielercoach",
                  f"DTSTAMP:{stamp}", f"DTSTART;VALUE=DATE:{s['datum'].replace('-', '')}",
                  f"SUMMARY:{s['titel']} ({s['duur_min']}')", f"DESCRIPTION:{oms}", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines)


# ---------------------------------------------------------------------------
# MAIL
# ---------------------------------------------------------------------------
def html_tabel(plan):
    rij = ""
    for s in plan["dagen"]:
        kr = f"<br><i>+ {s['kracht']['titel']}:</i> {s['kracht']['inhoud']}" if s.get("kracht") else ""
        duur = f"{s['duur_min']}'" if s["duur_min"] else "-"
        rij += (f"<tr><td><b>{s['dag'].capitalize()}</b><br>{s['datum'][8:]}/{s['datum'][5:7]}</td>"
                f"<td><b>{s['titel']}</b><br>{s['inhoud']}{kr}</td><td align='right'>{duur}</td><td align='right'>{s['tss']}</td></tr>")
    return ("<table cellpadding='6' style='border-collapse:collapse;font-family:Segoe UI,Arial;font-size:13px' border='1'>"
            "<tr style='background:#1f5fa8;color:white'><th>Dag</th><th>Training</th><th>Duur</th><th>TSS</th></tr>" + rij + "</table>")


def verstuur(onderwerp, html, images=None, attachments=None):
    images, attachments = images or {}, attachments or {}
    if DRY_RUN:
        os.makedirs("out", exist_ok=True)
        with open("out/mail.html", "w", encoding="utf-8") as f:
            f.write(f"<h3>{onderwerp}</h3>" + html)
        for n, b in images.items():
            open(f"out/{n}.png", "wb").write(b)
        for n, t in attachments.items():
            open(f"out/{n}", "w", encoding="utf-8").write(t)
        print("DRY_RUN: mail weggeschreven in out/")
        return
    msg = MIMEMultipart("mixed")
    msg["Subject"], msg["From"], msg["To"] = onderwerp, GMAIL_ADRES, EMAIL_ONTVANGER
    rel = MIMEMultipart("related")
    rel.attach(MIMEText(html, "html", "utf-8"))
    for n, b in images.items():
        img = MIMEImage(b, "png")
        img.add_header("Content-ID", f"<{n}>")
        img.add_header("Content-Disposition", "inline", filename=f"{n}.png")
        rel.attach(img)
    msg.attach(rel)
    for n, t in attachments.items():
        part = MIMEBase("text", "calendar", method="PUBLISH")
        part.set_payload(t.encode("utf-8"))
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=n)
        msg.attach(part)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(GMAIL_ADRES, GMAIL_APP_WACHTWOORD)
        s.send_message(msg)


# ---------------------------------------------------------------------------
# MODI
# ---------------------------------------------------------------------------
def bepaal_modus():
    if EVENT_NAME == "schedule":
        return "week_schema" if SCHEDULE_CRON == WEEK_CRON else "dag_check"
    return (os.environ.get("MODUS") or "dag_check").strip()


def weekhistoriek(tss_by_day, monday, n=12):
    out = []
    for i in range(n, 0, -1):
        m = monday - timedelta(days=7 * i)
        out.append((m.isoformat(), round(sum(tss_by_day.get((m + timedelta(days=j)).isoformat(), 0) for j in range(7)))))
    return out


def main():
    today = date.fromisoformat(os.environ["TODAY"]) if os.environ.get("TODAY") else datetime.now(TZ).date()
    state = load_state()
    modus = bepaal_modus()
    print("Modus:", modus, "datum:", today)

    acts, rhr, sleep, garmin_ftp = fetch_garmin(today)
    ftp, ftp_bron = effectieve_ftp(today, garmin_ftp, state)
    tss_by_day = daily_tss(acts, ftp)
    start = today - timedelta(days=180)
    rows = pmc(tss_by_day, start, today)
    huidig = rows[-1]

    if modus == "week_schema":
        # vrijdag t/m zondag: volgende week plannen, anders de lopende week
        monday = today + timedelta(days=7 - today.weekday()) if today.weekday() >= 4 else today - timedelta(days=today.weekday())
        plan = plan_week(monday, pmc(tss_by_day, start, monday), tss_by_day, ftp, state)
        state["plannen"][plan["maandag"]] = plan
        proj = dict(tss_by_day)
        for s in plan["dagen"]:
            proj[s["datum"]] = s["tss"]
        png = grafiek(pmc(proj, start, monday + timedelta(days=6)), plan, weekhistoriek(tss_by_day, monday))
        tekst = coach_tekst("Schrijf de inleiding bij het weekschema.",
                            {k: v for k, v in plan.items() if k != "dagen"} | {"sessies": [(s["dag"], s["titel"]) for s in plan["dagen"]]})
        red = "".join(f"<li>{r}</li>" for r in plan["redenen"]) or "<li>normale opbouw volgens fase</li>"
        html = (f"<div style='font-family:Segoe UI,Arial;font-size:14px'>"
                f"<p><b>Fase:</b> {plan['fase']} | blokweek {plan['blokweek']}/4{' (herstelweek)' if plan['herstelweek'] else ''}<br>"
                f"<b>Weekdoel:</b> {plan['doel_tss']} TSS (gepland {plan['gepland_tss']} TSS, {plan['gepland_uren']} u) | vorige week {plan['vorige_week_tss']} TSS<br>"
                f"<b>Fitheid (CTL):</b> {plan['ctl_start']} | <b>Vorm (TSB):</b> {plan['tsb_start']}<br>"
                f"<b>FTP voor zones:</b> {ftp} W ({ftp_bron})</p>"
                f"<p><b>Waarom deze belasting</b></p><ul>{red}</ul>"
                + (f"<p>{tekst}</p>" if tekst else "") + html_tabel(plan) +
                "<p><img src='cid:grafiek' style='max-width:100%'></p>"
                "<p style='color:#666;font-size:12px'>Kalenderbestand in bijlage. Gemiste trainingen niet inhalen. "
                "De dagelijkse check kan trainingen enkel lichter maken.</p></div>")
        verstuur(f"Weekschema {plan['maandag']} - {plan['fase']}", html, {"grafiek": png}, {"weekschema.ics": ics(plan)})

    elif modus == "dag_check":
        monday = today - timedelta(days=today.weekday())
        plan = state["plannen"].get(monday.isoformat())
        if not plan:
            plan = plan_week(monday, pmc(tss_by_day, start, monday), tss_by_day, ftp, state)
            state["plannen"][plan["maandag"]] = plan
        sessie = next(s for s in plan["dagen"] if s["datum"] == today.isoformat())
        niveau, punten, redenen = readiness(today, rhr, sleep, huidig["tsb"], huidig["ctl"], USER_FEEDBACK)
        nieuw, uitleg = pas_dag_aan(sessie, niveau, USER_FEEDBACK)
        state["dagchecks"][today.isoformat()] = {"niveau": niveau, "punten": punten, "redenen": redenen, "aangepast": nieuw != sessie}
        if nieuw != sessie:
            plan["dagen"] = [nieuw if s["datum"] == today.isoformat() else s for s in plan["dagen"]]
        gisteren = (today - timedelta(days=1)).isoformat()
        gepland_g = next((s["tss"] for s in plan["dagen"] if s["datum"] == gisteren), None)
        tekst = coach_tekst("Schrijf een korte dagboodschap (max 80 woorden).",
                            {"training": nieuw, "readiness_niveau": niveau, "redenen": redenen, "uitleg": uitleg})
        kleur = ["#2a9d8f", "#e9a23b", "#d1495b"][niveau]
        kr = f"<p><i>+ {nieuw['kracht']['titel']}:</i> {nieuw['kracht']['inhoud']}</p>" if nieuw.get("kracht") else ""
        html = (f"<div style='font-family:Segoe UI,Arial;font-size:14px'>"
                f"<p style='border-left:6px solid {kleur};padding-left:8px'><b>Readiness: {['goed', 'verminderd', 'laag'][niveau]}</b> "
                f"({punten} punten){': ' + '; '.join(redenen) if redenen else ''}</p>"
                f"<p><b>{nieuw['titel']}</b> ({nieuw['duur_min']}')<br>{nieuw['inhoud']}</p>{kr}<p>{uitleg}</p>"
                + (f"<p>{tekst}</p>" if tekst else "") +
                f"<p style='color:#666;font-size:12px'>Gisteren: {round(tss_by_day.get(gisteren, 0))} TSS gereden"
                f"{f' vs {gepland_g} gepland' if gepland_g is not None else ''}. CTL {huidig['ctl']:.0f} | TSB {huidig['tsb']:.0f}</p></div>")
        verstuur(f"Vandaag: {nieuw['titel']}", html)

    elif modus == "seizoen_overzicht":
        rij = "".join(f"<tr><td>{f[0]}</td><td>{f[1].strftime('%d/%m/%y')} - {f[2].strftime('%d/%m/%y')}</td>"
                      f"<td>{f[3]}</td><td>{f[4]}</td><td>{f[5]}</td></tr>" for f in FASES)
        html = ("<div style='font-family:Segoe UI,Arial;font-size:14px'><p><img src='cid:seizoen' style='max-width:100%'></p>"
                "<table border='1' cellpadding='5' style='border-collapse:collapse;font-size:13px'><tr><th>Fase</th><th>Periode</th>"
                "<th>Ramp CTL/week</th><th>Max kwaliteit</th><th>Kracht</th></tr>" + rij + "</table>"
                f"<p>Huidige CTL {huidig['ctl']:.0f}, TSB {huidig['tsb']:.0f}, FTP zones {ftp} W ({ftp_bron}).</p>"
                "<p><img src='cid:grafiek' style='max-width:100%'></p></div>")
        monday = today - timedelta(days=today.weekday())
        verstuur("Seizoensoverzicht 2027", html, {"seizoen": seizoen_grafiek(), "grafiek": grafiek(rows, None, weekhistoriek(tss_by_day, monday))})

    grens = (today - timedelta(days=120)).isoformat()
    state["plannen"] = {k: v for k, v in state["plannen"].items() if k >= grens}
    state["dagchecks"] = {k: v for k, v in state["dagchecks"].items() if k >= grens}
    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
