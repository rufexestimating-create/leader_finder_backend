"""ReachAgent's automatic runs. Both modes find companies the same way and send the same way; only the middle differs.

Without enrichment ("fast": no API key, no paid tool)
  1 find    Google Maps (gosom, which also collects the emails on each website), the BBB directory (website, owner's name)
            and OpenStreetMap, all at once for "<company type> in <city>"; merged, one company per website
  2 save    new companies only (a website already in ReachAgent is skipped)
  3 read    each company's website, up to 7 pages (team, about, contact), with a real browser for pages built by
            JavaScript or behind a robot check: emails, phone, social links, the people it names
  4 emails  one address per company: a named person's email on the site, else a named person's email guessed and
            confirmed by the company's own mail server, else the company address (info@, office@)
  5 send    the message written for this run, else the agent message from Settings

With enrichment ("smart": the user's own tool keys)
  1 find, 2 save as above, then
  3 enrich  every company goes through the 8-step pipeline (engine.py) run by the lead finder loop: the decision makers
            and their emails from Hunter, checked by Reoon, a personal line written by the AI; only verified people are
            picked
  4 send    "Your email" from Settings, with each person's personal line

Bulk send (the user's own list and message)
  1 check   every address: written right, its domain takes email, not emailed before, and Reoon's check when connected
  2 save    the list, one company per domain, so it shows in Results
  3 send    the user's message, {{greeting}} being "Hi John," when the list gives a name, else "Hi there,"

Each run finds companies on its own thread, up to MAX_PARALLEL_SCANS runs at a time; the rest wait in the queue.
Sending is one email per tick, with a gap, within the daily limit and test mode, so a run can be stopped at any moment
and carries on after a restart or the next day. The gap is kept per mailbox, so several runs never send faster than one.
"""
import logging
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

from app.core.config import settings as config
from app.db.supabase import get_supabase
from app.services.lead_finder import directories, gmaps, keys, listings, mailbox, mailcheck, osm, store, website
from app.services.lead_finder.listings.profile import state_name
from app.services.lead_finder.browser import Browser
from app.services.lead_finder.constants import ALWAYS_SKIP, STEP_IDS, category_for, is_us, type_label
from app.services.lead_finder.providers import ProviderError, ReoonVerifier

log = logging.getLogger("uvicorn.error")

RUNS = "prospect_agent_runs"
STEPS = {
    "fast": [("find", "Find companies (Google Maps, BBB, OpenStreetMap)"), ("save", "Save new companies"),
             ("read", "Read their websites (team, about and contact pages)"),
             ("emails", "Find an email for each"), ("send", "Send the message")],
    "smart": [("find", "Find companies on Google Maps"), ("save", "Save new companies"),
              ("enrich", "Find the owners and their emails (Hunter), check them (Reoon), write personal lines (AI)"),
              ("send", "Send your email to the verified people")],
    "bulk": [("check", "Check every email on your list"), ("save", "Save the list"), ("send", "Send your message")],
}
_EMAIL = re.compile(r"^[a-z0-9][a-z0-9._%+-]{0,63}@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)*\.[a-z]{2,24}$")
TEST_GAP = (55, 70)       # seconds between test emails (they all go to you)
REAL_GAP = (60, 180)      # seconds between real emails
BOUNCE_LIMIT = 3
EMAIL_CHECK_SECONDS = 60  # per company, for confirming guessed emails with its mail server
_LEAD = ("owner", "founder", "president", "ceo", "principal", "partner", "managing")

ACTIVE = ["queued", "running", "enriching", "sending", "waiting"]

_threads: list[threading.Thread] = []
# Two runs saving at the same moment could both pick a company neither had saved yet
_save_lock = threading.Lock()
# When each user's mailbox may send its next email, whichever run it belongs to
_next_send: dict[str, datetime] = {}


def _db():
    return get_supabase()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- Runs ----------

DIRECTORY_FIND = "Find companies in your directory (its list pages and company pages)"


def new_steps(mode: str = "fast", source: str | None = None) -> list[dict]:
    return [{"id": i, "label": DIRECTORY_FIND if i == "find" and source == "directory" else label, "state": "pending", "note": ""}
            for i, label in STEPS.get(mode, STEPS["fast"])]


def start(user_id: str, filters: dict) -> dict:
    mode = filters.get("mode", "fast")
    row = {"user_id": user_id, "mode": mode, "filters": filters, "status": "queued",
           "steps": new_steps(mode, filters.get("source")), "counts": {}, "processed": []}
    return _db().table(RUNS).insert(row).execute().data[0]


def list_runs(user_id: str, limit: int = 10) -> list[dict]:
    return (_db().table(RUNS).select("*").eq("user_id", user_id).order("created_at", desc=True).limit(limit).execute().data)


def active_count(user_id: str) -> int:
    res = _db().table(RUNS).select("id", count="exact").eq("user_id", user_id).in_("status", ACTIVE).execute()
    return res.count or 0


def wake_waiting(user_id: str) -> None:
    """Runs paused by the daily limit re-check it now (e.g. after the user raised it) instead of waiting for tomorrow"""
    _db().table(RUNS).update({"next_send_at": _now().isoformat()}).eq("user_id", user_id).eq("status", "waiting").execute()


def queue_position(run_id: str) -> int:
    """1 when this queued run is next to start finding companies"""
    queued = _db().table(RUNS).select("id").eq("status", "queued").order("created_at").execute().data
    return next((i for i, r in enumerate(queued, 1) if r["id"] == run_id), 0)


def get(user_id: str, run_id: str) -> dict | None:
    rows = _db().table(RUNS).select("*").eq("user_id", user_id).eq("id", run_id).limit(1).execute().data
    if not rows:
        return None
    companies = (_db().table(store.COMPANIES).select(store.WITH_CONTACTS).eq("user_id", user_id)
                 .eq("agent_run_id", run_id).order("created_at").execute().data)
    return {**rows[0], "companies": [store._with_contacts(c) for c in companies]}


STOPPED_NOTE = "The agent run was stopped before this company was looked into."


def stop(user_id: str, run_id: str) -> dict | None:
    rows = (_db().table(RUNS).update({"status": "stopped", "finished_at": _now().isoformat(), "updated_at": _now().isoformat()})
            .eq("user_id", user_id).eq("id", run_id).in_("status", ACTIVE).execute().data)
    if rows and rows[0].get("mode") == "smart":
        # Companies still waiting for enrichment don't spend credits after a stop
        (_db().table(store.COMPANIES).update({"status": "failed", "error": STOPPED_NOTE,
                                              "finished_at": _now().isoformat()})
         .eq("agent_run_id", run_id).eq("status", "queued").execute())
    return rows[0] if rows else None


class ResumeError(Exception):
    """Why a run can't carry on; the message is shown to the user"""


def resume(user_id: str, run_id: str) -> dict:
    """Carry on a failed or stopped run from where it ended: sending if its emails were found, enrichment if its
    companies were saved, reading the websites it hadn't read, else a fresh search (companies already saved are skipped,
    emails already sent are never sent again)."""
    rows = _db().table(RUNS).select("*").eq("user_id", user_id).eq("id", run_id).limit(1).execute().data
    if not rows:
        raise ResumeError("This run doesn't exist.")
    r = rows[0]
    if r["status"] not in ("failed", "stopped"):
        raise ResumeError("This run is still working or already finished.")
    if any(t.is_alive() and t.name == f"agent-search-{run_id}" for t in _threads):
        raise ResumeError("This run is still stopping. Try again in a few seconds.")
    mode = r.get("mode") or "fast"
    steps = [dict(s) for s in (r.get("steps") or new_steps(mode))]
    state = {s["id"]: s["state"] for s in steps}
    counts = dict(r.get("counts") or {})
    patch: dict = {"error": None, "finished_at": None}

    def mark(step_id: str, note: str) -> None:
        for s in steps:
            if s["id"] == step_id:
                s["state"], s["note"] = "running", note

    def unfail() -> None:
        for s in steps:
            if s["state"] == "failed":
                s["state"], s["note"] = "pending", ""

    left = (_db().table(store.COMPANIES).select("id").eq("agent_run_id", run_id).eq("status", "enriching").limit(1)
            .execute().data) if mode == "fast" else []
    if state.get("send") in ("running", "done", "failed") or (mode == "bulk" and state.get("send") == "pending" and counts.get("emails")):
        unfail()
        mark("send", "Carrying on")
        patch.update(status="sending", next_send_at=_now().isoformat())
    elif mode == "bulk":
        raise ResumeError("This list was stopped before its emails were checked. Start a new bulk send with it.")
    elif mode == "smart" and state.get("save") == "done":
        # Companies the stop kept out of enrichment go back into the queue
        (_db().table(store.COMPANIES).update({"status": "queued", "error": None, "finished_at": None})
         .eq("agent_run_id", run_id).eq("status", "failed").eq("error", STOPPED_NOTE).execute())
        unfail()
        mark("enrich", "Carrying on")
        patch.update(status="enriching")
    elif left:
        unfail()  # the search carries on with the websites it hadn't read
        patch.update(status="queued")
    elif mode == "fast" and state.get("read") == "done":
        unfail()
        mark("send", "Carrying on")
        patch.update(status="sending", next_send_at=_now().isoformat())
    else:
        # It ended while finding companies: search again; the ones it already saved are skipped
        patch.update(status="queued", steps=new_steps(mode, (r.get("filters") or {}).get("source")), counts={})
    if "steps" not in patch:
        patch["steps"] = steps
    if "counts" not in patch:
        counts.pop("current", None)
        patch["counts"] = counts
    _add_log(patch["counts"], "Carrying on from where it stopped")
    updated = (_db().table(RUNS).update({**patch, "updated_at": _now().isoformat()}).eq("id", run_id)
               .in_("status", ["failed", "stopped"]).execute().data)
    if not updated:
        raise ResumeError("This run changed in the meantime. Refresh and try again.")
    return updated[0]


def _save(run_id: str, patch: dict) -> None:
    _db().table(RUNS).update({**patch, "updated_at": _now().isoformat()}).eq("id", run_id).execute()


def _status(run_id: str) -> str:
    rows = _db().table(RUNS).select("status").eq("id", run_id).limit(1).execute().data
    return rows[0]["status"] if rows else "stopped"


class _Run:
    """The live state of one run: every change is written straight away so the screen can follow it"""

    def __init__(self, row: dict):
        self.id = row["id"]
        self.steps = row.get("steps") or new_steps()
        self.counts = dict(row.get("counts") or {})

    def step(self, sid: str, state: str, note: str = ""):
        for s in self.steps:
            if s["id"] == sid:
                s["state"], s["note"] = state, note or s.get("note", "")
        _save(self.id, {"steps": self.steps, "counts": self.counts})

    def count(self, **kv):
        self.counts.update(kv)
        _save(self.id, {"counts": self.counts})

    def log(self, text: str, **kv):
        """One line in the live activity feed (the latest 40 are kept)"""
        self.counts["log"] = (self.counts.get("log") or [])[-39:] + [{"t": _now().isoformat(), "text": text}]
        self.count(**kv)

    def stopped(self) -> bool:
        return _status(self.id) == "stopped"


# ---------- Steps 1-4: find, save, read, emails ----------

def _query(f: dict, word: str | None = None) -> str:
    place = ", ".join(x for x in (f.get("city"), f.get("state"), None if is_us(f.get("country")) else f.get("country")) if x)
    return f"{word or type_label(f['company_type']).lower()} in {place}"


# Other words people use for the same kind of company: each one is a separate Google Maps search (about 120 places each)
_MORE_WORDS = {
    "gc": ["construction company", "building contractor", "commercial contractor", "residential contractor", "construction services",
           "renovation contractor", "builders", "construction management company",
           "home builder", "remodeling contractor", "home improvement contractor", "licensed contractor",
           "custom home builder", "framing contractor", "masonry contractor", "concrete contractor",
           "structural contractor", "interior contractor", "home renovation company", "construction firm",
           "building company", "contracting company", "general contracting", "construction group"],
    "sub": ["electrical contractor", "plumbing contractor", "hvac contractor", "roofing contractor", "concrete contractor",
            "drywall contractor", "painting contractor", "flooring contractor", "mechanical contractor",
            "framing contractor", "masonry contractor", "glazing contractor", "fire protection contractor",
            "solar contractor", "tile contractor", "finish carpentry contractor", "excavation contractor",
            "steel contractor", "insulation contractor", "specialty contractor", "trade contractor",
            "site contractor", "demolition contractor"],
    "design_build": ["design build contractor", "design and build company", "architecture and construction",
                     "custom home design build", "design build firm", "integrated design build",
                     "design build general contractor", "turnkey construction", "full service contractor",
                     "single source contractor", "design construction company"],
    "cm": ["construction management company", "construction project management", "owner's representative construction",
           "general contractor", "construction manager", "program management construction",
           "construction consulting firm", "project management construction"],
    "developer": ["real estate developer", "property developer", "commercial real estate developer", "residential developer",
                  "real estate development company", "land developer", "mixed use developer",
                  "multifamily developer", "homebuilder developer"],
    "home_builder": ["custom home builder", "new home builder", "residential builder", "luxury home builder",
                     "home construction company", "single family builder", "production home builder",
                     "semi-custom home builder", "spec home builder", "move-in ready homes",
                     "new construction homes", "home construction contractor"],
    "remodeler": ["remodeling contractor", "kitchen remodeling", "bathroom remodeling", "home renovation",
                  "basement finishing", "home improvement contractor", "general contractor",
                  "whole home remodel", "room addition contractor", "house renovation company",
                  "home remodeling company", "renovation company"],
    "architect": ["architecture firm", "residential architect", "commercial architect", "architectural design",
                  "architectural studio", "architecture studio", "building designer", "home designer",
                  "licensed architect", "architecture office", "design architect", "architectural services"],
    "engineer": ["structural engineer", "civil engineering firm", "mep engineering firm", "engineering consultant",
                 "engineering company", "structural engineering firm", "civil engineer",
                 "engineering consulting firm", "mechanical engineering firm", "electrical engineering firm",
                 "geotechnical engineer", "environmental engineer"],
    "commercial_contractor": ["commercial construction company", "commercial general contractor",
                              "tenant improvement contractor", "commercial builder", "office build out contractor",
                              "commercial renovation contractor", "retail contractor", "industrial contractor",
                              "warehouse contractor", "commercial remodeling company"],
    "residential_contractor": ["residential construction company", "home renovation contractor",
                               "residential general contractor", "residential builder", "house contractor",
                               "residential remodeling contractor", "custom residential contractor",
                               "home addition contractor", "residential construction services"],
    "adu_builder": ["adu contractor", "accessory dwelling unit builder", "granny flat builder",
                    "garage conversion contractor", "backyard cottage builder", "in-law suite contractor",
                    "casita builder", "secondary unit contractor", "adu construction company"],
    "pool_contractor": ["pool builder", "swimming pool contractor", "pool construction company",
                        "custom pool builder", "pool and spa contractor", "inground pool builder",
                        "gunite pool contractor", "fiberglass pool installer", "pool remodeling contractor"],
    "landscape_contractor": ["landscaping company", "landscape design build", "hardscape contractor",
                              "landscape architect", "landscape design company", "lawn care company",
                              "outdoor design company", "garden design company", "irrigation contractor",
                              "landscape construction company"],
    "outdoor_contractor": ["patio contractor", "deck builder", "pergola builder", "outdoor kitchen contractor",
                           "hardscape contractor", "fence contractor", "outdoor living contractor",
                           "patio cover contractor", "gazebo builder", "outdoor structure contractor",
                           "backyard contractor"],
    "architectural_firm": ["architecture firm", "architectural design firm", "commercial architecture firm",
                           "architectural studio", "full service architecture firm",
                           "architecture and planning firm", "urban design firm", "architectural consulting firm"],
    "structural_engineering": ["structural engineering firm", "structural engineer", "structural design consultant",
                               "structural engineering company", "building structural engineer",
                               "seismic engineering firm", "structural consulting engineer"],
    "interior": ["interior design firm", "interior decorator", "commercial interior design",
                 "residential interior design", "interior design company", "interior design studio",
                 "interior design consultant", "home interior designer", "office interior designer",
                 "hospitality interior design", "interior architecture firm"],
    "supplier": ["building materials supplier", "lumber yard", "construction supply", "tile supplier",
                 "plumbing supply", "electrical supply", "building supply company",
                 "construction materials company", "wholesale contractor supply",
                 "flooring supplier", "roofing supplier", "windows and doors supplier"],
}


# Metro-area cities to search when the limit exceeds what one city's queries can cover (~120 results each)
_NEARBY = {
    "phoenix": ["Scottsdale", "Mesa", "Tempe", "Chandler", "Gilbert", "Glendale", "Peoria", "Surprise", "Avondale", "Goodyear"],
    "scottsdale": ["Phoenix", "Mesa", "Tempe", "Chandler", "Gilbert", "Glendale", "Peoria", "Fountain Hills"],
    "houston": ["Sugar Land", "Pearland", "Pasadena", "Katy", "The Woodlands", "Baytown", "League City", "Friendswood", "Conroe", "Cypress"],
    "dallas": ["Fort Worth", "Arlington", "Plano", "Irving", "Garland", "Frisco", "McKinney", "Grand Prairie", "Denton", "Carrollton"],
    "fort worth": ["Dallas", "Arlington", "Mansfield", "Euless", "Bedford", "Hurst", "Keller", "Southlake", "Grapevine"],
    "los angeles": ["Long Beach", "Glendale", "Burbank", "Pasadena", "Torrance", "El Monte", "Downey", "Inglewood", "West Covina", "Pomona"],
    "san diego": ["Chula Vista", "El Cajon", "Escondido", "Oceanside", "Carlsbad", "Vista", "San Marcos", "Encinitas", "National City"],
    "san jose": ["Santa Clara", "Sunnyvale", "Fremont", "Oakland", "Hayward", "Milpitas", "Campbell", "Cupertino", "Mountain View"],
    "san francisco": ["Oakland", "Berkeley", "Daly City", "South San Francisco", "San Mateo", "Fremont", "Richmond", "Walnut Creek"],
    "chicago": ["Aurora", "Joliet", "Naperville", "Rockford", "Elgin", "Evanston", "Schaumburg", "Waukegan", "Cicero", "Bolingbrook"],
    "san antonio": ["New Braunfels", "Schertz", "Converse", "Universal City", "Seguin", "Kyle", "Buda", "San Marcos"],
    "austin": ["Round Rock", "Cedar Park", "Pflugerville", "Georgetown", "Kyle", "Buda", "Leander", "San Marcos"],
    "denver": ["Aurora", "Lakewood", "Thornton", "Arvada", "Westminster", "Pueblo", "Centennial", "Boulder", "Highlands Ranch"],
    "atlanta": ["Marietta", "Roswell", "Sandy Springs", "Johns Creek", "Alpharetta", "Smyrna", "Peachtree City", "Duluth"],
    "miami": ["Fort Lauderdale", "Hialeah", "Hollywood", "Pompano Beach", "Coral Springs", "Pembroke Pines", "Miramar", "Deerfield Beach"],
    "orlando": ["Kissimmee", "Sanford", "Ocoee", "Apopka", "Winter Park", "Lakeland", "Daytona Beach", "Palm Bay"],
    "tampa": ["St. Petersburg", "Clearwater", "Brandon", "Largo", "Riverview", "Sarasota", "Bradenton", "Lakeland"],
    "jacksonville": ["St. Augustine", "Orange Park", "Fernandina Beach", "Palatka", "Daytona Beach"],
    "seattle": ["Bellevue", "Tacoma", "Kirkland", "Redmond", "Renton", "Everett", "Shoreline", "Kent", "Federal Way"],
    "bellevue": ["Seattle", "Kirkland", "Redmond", "Issaquah", "Bothell", "Renton", "Mercer Island"],
    "las vegas": ["Henderson", "North Las Vegas", "Summerlin", "Boulder City", "Pahrump", "Enterprise"],
    "henderson": ["Las Vegas", "North Las Vegas", "Boulder City", "Enterprise", "Summerlin"],
    "portland": ["Beaverton", "Hillsboro", "Gresham", "Lake Oswego", "Tigard", "Tualatin", "Milwaukie", "Vancouver"],
    "minneapolis": ["St. Paul", "Bloomington", "Plymouth", "Edina", "Burnsville", "Eden Prairie", "Maple Grove", "Coon Rapids"],
    "kansas city": ["Overland Park", "Olathe", "Lenexa", "Shawnee", "Lee's Summit", "Independence", "Blue Springs"],
    "columbus": ["Dublin", "Westerville", "Gahanna", "Grove City", "Hilliard", "Worthington", "Delaware", "Newark"],
    "indianapolis": ["Carmel", "Fishers", "Noblesville", "Greenwood", "Lawrence", "Anderson", "Muncie", "Kokomo"],
    "charlotte": ["Concord", "Gastonia", "Rock Hill", "Mooresville", "Huntersville", "Kannapolis", "Matthews"],
    "raleigh": ["Durham", "Cary", "Chapel Hill", "Apex", "Morrisville", "Garner", "Clayton", "Wake Forest"],
    "nashville": ["Murfreesboro", "Franklin", "Brentwood", "Hendersonville", "Smyrna", "Spring Hill", "Clarksville"],
    "memphis": ["Germantown", "Collierville", "Bartlett", "Southaven", "Horn Lake", "Olive Branch", "Jackson"],
    "louisville": ["Jeffersonville", "New Albany", "Clarksville", "Lexington", "Bowling Green", "Elizabethtown"],
    "richmond": ["Henrico", "Chesterfield", "Colonial Heights", "Hopewell", "Petersburg", "Fredericksburg"],
    "virginia beach": ["Norfolk", "Chesapeake", "Portsmouth", "Hampton", "Newport News", "Suffolk"],
    "baltimore": ["Towson", "Columbia", "Dundalk", "Rockville", "Bethesda", "Frederick", "Annapolis"],
    "philadelphia": ["Camden", "Cherry Hill", "Wilmington", "Chester", "Norristown", "King of Prussia", "Allentown"],
    "pittsburgh": ["McKeesport", "Bethel Park", "Monroeville", "Cranberry Township", "Murrysville", "New Castle"],
    "cleveland": ["Akron", "Parma", "Euclid", "Lakewood", "Mentor", "Lorain", "Strongsville", "Medina"],
    "detroit": ["Dearborn", "Warren", "Sterling Heights", "Troy", "Livonia", "Ann Arbor", "Southfield", "Flint"],
    "milwaukee": ["Racine", "Kenosha", "Waukesha", "West Allis", "Wauwatosa", "Brookfield", "Madison"],
    "st. louis": ["Clayton", "Florissant", "Chesterfield", "Belleville", "O'Fallon", "St. Charles", "Kirkwood"],
    "new orleans": ["Metairie", "Kenner", "Slidell", "Chalmette", "Baton Rouge", "Mandeville", "Covington"],
    "oklahoma city": ["Norman", "Edmond", "Midwest City", "Moore", "Broken Arrow", "Tulsa", "Lawton"],
    "tulsa": ["Broken Arrow", "Owasso", "Bixby", "Jenks", "Claremore", "Oklahoma City", "Sapulpa"],
    "albuquerque": ["Rio Rancho", "Santa Fe", "Farmington", "Las Cruces", "Roswell", "Clovis"],
    "tucson": ["Marana", "Oro Valley", "Sahuarita", "Green Valley", "Sierra Vista", "Casa Grande"],
    "salt lake city": ["West Valley City", "Provo", "West Jordan", "Orem", "Sandy", "Ogden", "Layton", "St. George"],
    "sacramento": ["Elk Grove", "Roseville", "Folsom", "Rancho Cordova", "Citrus Heights", "Stockton", "Modesto"],
    "fresno": ["Clovis", "Visalia", "Madera", "Tulare", "Hanford", "Bakersfield", "Merced"],
    "bakersfield": ["Delano", "Ridgecrest", "Tehachapi", "Visalia", "Tulare", "Fresno"],
    "riverside": ["San Bernardino", "Ontario", "Moreno Valley", "Fontana", "Rialto", "Victorville", "Temecula"],
    "anaheim": ["Santa Ana", "Irvine", "Garden Grove", "Orange", "Fullerton", "Huntington Beach", "Costa Mesa"],
    "irvine": ["Anaheim", "Santa Ana", "Costa Mesa", "Newport Beach", "Lake Forest", "Mission Viejo", "Laguna Niguel"],
    "boise": ["Nampa", "Meridian", "Caldwell", "Twin Falls", "Idaho Falls", "Pocatello"],
    "spokane": ["Spokane Valley", "Coeur d'Alene", "Post Falls", "Kennewick", "Richland", "Pasco"],
    "columbia": ["Lexington", "Irmo", "Sumter", "Florence", "Rock Hill", "Greenville", "Spartanburg"],
    "greenville": ["Spartanburg", "Anderson", "Simpsonville", "Mauldin", "Greer", "Taylors"],
    "birmingham": ["Hoover", "Vestavia Hills", "Tuscaloosa", "Auburn", "Huntsville", "Montgomery"],
    "huntsville": ["Decatur", "Madison", "Athens", "Cullman", "Gadsden", "Birmingham"],
    "little rock": ["North Little Rock", "Conway", "Benton", "Sherwood", "Fayetteville", "Fort Smith"],
    "omaha": ["Council Bluffs", "Bellevue", "Lincoln", "Papillion", "La Vista", "Fremont"],
    "wichita": ["Derby", "Andover", "Haysville", "Goddard", "Newton", "Hutchinson"],
    "el paso": ["Las Cruces", "Juarez", "Sunland Park", "Horizon City", "Socorro", "Anthony"],
    "corpus christi": ["Rockport", "Victoria", "Laredo", "McAllen", "Edinburg", "Mission"],
    "lubbock": ["Amarillo", "Midland", "Odessa", "Abilene", "San Angelo"],
    "new york": ["Newark", "Jersey City", "Yonkers", "Paterson", "Elizabeth", "Bridgeport", "Staten Island", "Brooklyn"],
    "brooklyn": ["Manhattan", "Queens", "Bronx", "Staten Island", "Newark", "Jersey City", "Yonkers"],
    "boston": ["Cambridge", "Quincy", "Brockton", "Newton", "Worcester", "Lowell", "Springfield", "Providence"],
    "washington": ["Arlington", "Alexandria", "Bethesda", "Silver Spring", "Rockville", "Fairfax", "Reston"],
}


def _queries(f: dict, limit: int) -> list[str]:
    """One Google Maps search per ~100 companies wanted, each with a different word for the same kind of company.
    For large limits, also searches nearby metro cities to go past the ~120-per-query Google Maps cap."""
    words = [None, *_MORE_WORDS.get(f.get("company_type") or "", [])]
    per_city = max(1, -(-limit // 100))
    base = [_query(f, w) for w in words[:per_city]]
    # When the limit exceeds what this city's word list can cover, add nearby metro cities
    if limit > len(words) * 100 and f.get("city") and f.get("state"):
        nearby = _NEARBY.get((f["city"] or "").lower(), [])
        remaining = limit - len(words) * 100
        per_nearby = max(1, -(-remaining // (100 * max(1, len(nearby)))))
        for city in nearby:
            city_f = {**f, "city": city}
            base += [_query(city_f, w) for w in words[:per_nearby]]
    return base


def _lead_first(people: list[dict]) -> list[dict]:
    return sorted(people, key=lambda p: 0 if any(w in (p.get("title") or "").lower() for w in _LEAD) else 1)


def _pick_contact(company: dict, domain: str, site: website.SiteData) -> tuple[dict | None, str]:
    """The one person (or company address) to email, and a note saying how it was found"""
    own = [e for e in site.emails if website._same_site(e.split("@")[1], domain)]
    free = [e for e in site.emails if e.split("@")[1] in mailcheck.FREE_MAIL]
    people = _lead_first(site.people)

    def person(p: dict, email: str, status: str, source: str) -> dict:
        return {"name": p["name"], "title": p.get("title") or None, "email": email, "email_status": status,
                "email_source": source, "verified_at": store.now_iso() if status == "valid" else None}

    for e in own:
        p = mailcheck.owner_of(e, people, domain)
        if p:
            return person(p, e, "unknown", "Website"), f"{p['name']}'s email is on the website"
    note = ""
    if people:
        deadline = time.monotonic() + EMAIL_CHECK_SECONDS
        d = mailcheck.check_domain(domain)
        if d.verifiable:
            pattern = mailcheck.learn_pattern(own, people, domain)
            for p in people[:2]:
                e = mailcheck.find_email(d, p["name"], domain, pattern, deadline)
                if e:
                    return (person(p, e, "valid", "Guessed from the name, confirmed by their mail server"),
                            f"{p['name']}'s email confirmed by their mail server")
            note = f"{people[0]['name']}'s email couldn't be confirmed"
        else:
            note = d.reason
    company_email = next((e for e in own if mailcheck.is_role(e)), own[0] if own else (free[0] if free else None))
    if company_email:
        contact = {"name": company["name"], "title": "Company email", "email": company_email, "email_status": "unknown",
                   "email_source": "Website", "verified_at": None}
        return contact, f"Company email from the website{f'. {note}' if note else ''}"
    return None, note or "No email on the website"


def _company_steps(domain: str, site: website.SiteData, contact: dict | None, how: str, found_on: str = "Google Maps") -> list[dict]:
    read = f"Read {len(site.pages)} page(s){' with a real browser' if site.via_browser else ''}"
    notes = {
        "website": f"Found on {found_on}: {domain}",
        "cache": "Agent run without enrichment: nothing looked up in paid tools",
        "read": read if site.pages else f"Couldn't read the website ({site.error})",
        "extract": f"{len(site.emails)} email(s), {len(site.phones)} phone(s), {len(site.socials)} social link(s)",
        "people": ", ".join(f"{p['name']} ({p.get('title') or '?'})" for p in site.people[:3]) or "The website names no one",
        "emails": how,
        "verify": "Confirmed by their mail server" if contact and contact["email_status"] == "valid" else "Not checked",
        "line": "The agent message from Settings (no personal line)",
    }
    return [{"id": s, "state": "done", "note": notes[s]} for s in STEP_IDS]


def _bulk(row: dict) -> None:
    """Bulk send: check the user's list, save it, then the normal sending takes over"""
    run, f, uid = _Run(row), row["filters"], row["user_id"]
    try:
        recips = f.get("recipients") or []
        run.log(f"Checking {len(recips)} addresses", total=len(recips))
        run.step("check", "running", f"0 of {len(recips)}")
        settings = store.get_settings(uid)
        reoon = (keys.load(uid).get("reoon") or {}).get("key") if settings.get("tools", {}).get("verifier", True) else None
        seen, good, removed = set(), [], 0
        with httpx.Client() as client:
            verifier = ReoonVerifier(reoon, client) if reoon else None
            for i, r in enumerate(recips, 1):
                if run.stopped():
                    return
                e = r["email"].lower()
                reason, status = None, "unknown"
                if e in seen:
                    reason = "listed twice"
                elif not _EMAIL.match(e):
                    reason = "not a valid email address"
                elif not mailcheck.receives_email(e.split("@")[1]):
                    reason = "its domain doesn't receive email"
                elif _emailed_before(uid, e):
                    reason = "already emailed before"
                elif _emailed_recently_anywhere(e):
                    reason = "already contacted recently by another user"
                elif verifier:
                    try:
                        status = verifier.verify(e)
                        if status == "invalid":
                            reason = "Reoon says this mailbox doesn't exist"
                    except ProviderError as err:
                        run.log(f"Reoon stopped checking: {err}")
                        if err.fatal:
                            verifier = None
                seen.add(e)
                if reason:
                    removed += 1
                    run.log(f"Removed {e}: {reason}")
                else:
                    good.append({**r, "email": e, "status": status})
                run.count(checked=i, emails=len(good), removed=removed)
                if i % 10 == 0 or i == len(recips):
                    run.step("check", "running", f"{i} of {len(recips)}: {len(good)} good, {removed} removed")
        run.step("check", "done", f"{len(good)} ready to send, {removed} removed")
        if not good:
            run.step("save", "done", "Nothing to save")
            run.step("send", "done", "Nothing to send")
            _save(run.id, {"status": "done", "finished_at": _now().isoformat()})
            return

        # One company per domain (each free-mail address is its own), so the list shows in Results like any other
        groups: dict[str, list[dict]] = {}
        for r in good:
            domain = r["email"].split("@")[1]
            groups.setdefault(r["email"] if domain in mailcheck.FREE_MAIL else domain, []).append(r)
        rows = []
        for key, people in groups.items():
            domain = key if "@" not in key else None
            name = next((p["company"] for p in people if p.get("company")), None) or (domain or people[0].get("name") or key)
            r = store.company_row(uid, {"name": name, "website": domain or "", "country": "", "city": "", "company_type": None}, "search")
            r.update(status="ready", agent_run_id=run.id, finished_at=store.now_iso(),
                     steps=[{"id": s, "state": "done", "note": "Added from your bulk list"} for s in STEP_IDS])
            rows.append(r)
        saved = _db().table(store.COMPANIES).insert(rows).execute().data
        for company, people in zip(saved, groups.values()):
            store.replace_contacts(company, [{
                "name": p.get("name") or p["email"], "title": None, "email": p["email"],
                "email_status": "valid" if p["status"] == "valid" else "catch_all" if p["status"] == "catch_all" else "unknown",
                "email_source": "Your list", "linkedin": None, "personal_line": "", "selected": True,
                "verified_at": store.now_iso() if p["status"] != "unknown" else None,
            } for p in people])
        run.log(f"Saved {len(good)} people at {len(saved)} companies", new=len(saved))
        run.step("save", "done", f"{len(good)} people saved")
        run.step("send", "running", "Starting")
        _save(run.id, {"status": "sending", "next_send_at": _now().isoformat()})
    except Exception as e:
        log.warning("agent bulk run %s failed: %s: %s", run.id, type(e).__name__, e)
        _save(run.id, {"status": "failed", "error": "Something went wrong while checking your list. Try again.", "finished_at": _now().isoformat()})


def _place(f: dict) -> str:
    return ", ".join(x for x in (f.get("city"), f.get("state"), f.get("country")) if x)


def _find(f: dict, limit: int, run: "_Run") -> tuple[list[dict], dict[str, int]]:
    """Every source at once: Google Maps on this thread, BBB and OpenStreetMap beside it. Each place comes back as
    {name, website, phone, address, rating, reviews, category, sources, emails, people, founded_year}, plus how many
    each source gave. Raises MapsError only when no source answered."""
    extra: dict[str, list] = {"bbb": [], "osm": []}
    failed: dict[str, str] = {}
    lock = threading.Lock()
    so_far = {"Google Maps": 0, "BBB": 0, "OpenStreetMap": 0}
    gosom_done = threading.Event()

    def tell(source: str, n: int):
        with lock:
            if so_far[source] == n:
                return
            so_far[source] = n
            note = ", ".join(f"{k} {v}" for k, v in so_far.items())
            run.step("find", "running", f"So far: {note}")
            run.count(found=sum(so_far.values()))

    def side():
        try:
            osm_found = osm.search(f["company_type"], _place(f), limit * 2)
            extra["osm"] = osm_found
            tell("OpenStreetMap", len(osm_found))
            with lock:
                run.log(f"OpenStreetMap: {len(osm_found)} companies with a website")
        except Exception as e:
            failed["OpenStreetMap"] = str(e) if isinstance(e, osm.OsmError) else "OpenStreetMap couldn't be searched"
        if is_us(f.get("country")):
            try:
                # Stops once Google Maps is done and a few minutes have passed, so BBB never holds the run up for long
                extra["bbb"] = directories.bbb(f["company_type"], f.get("city") or "", f.get("state"), limit,
                                               progress=lambda n: tell("BBB", n), stop=lambda: gosom_done.wait(0) and over())
            except directories.DirectoryError as e:
                failed["BBB"] = str(e)
            except Exception as e:
                log.warning("bbb search failed: %s: %s", type(e).__name__, e)
                failed["BBB"] = "BBB couldn't be searched"

    grace = {"until": None}

    def over() -> bool:
        if grace["until"] is None:
            grace["until"] = datetime.now(timezone.utc) + timedelta(minutes=3)
        return datetime.now(timezone.utc) > grace["until"]

    helper = threading.Thread(target=side, name="agent-sources", daemon=True)
    helper.start()
    maps: list[dict] = []
    try:
        # gosom's own email pass doubles the search's time on a small server; the website reader finds those emails anyway
        maps = gmaps.search(_queries(f, limit), limit, emails=limit <= 20, progress=lambda n: tell("Google Maps", n))
        with lock:
            run.log(f"Google Maps: {len(maps)} places")
    except gmaps.MapsError as e:
        failed["Google Maps"] = str(e)
    gosom_done.set()
    helper.join(timeout=900)
    if extra["bbb"]:
        run.log(f"BBB: {len(extra['bbb'])} companies with a website and their owners")

    for name, why in failed.items():
        run.log(f"{name}: {why}")
    lists = [
        [{**p, "sources": [{"label": "Google Maps", "url": p["maps_url"]}], "people": [], "founded_year": None} for p in maps],
        [{"name": b["name"], "website": b["website"], "phone": b["phone"], "address": b["address"], "rating": None,
          "reviews": None, "category": "", "sources": [{"label": "BBB", "url": b["bbb_url"]}], "emails": [],
          "people": b["people"], "founded_year": b["founded_year"]} for b in extra["bbb"]],
        [{"name": o["name"], "website": o["website"], "phone": o["phone"], "address": o["address"], "rating": None,
          "reviews": None, "category": "", "sources": [{"label": "OpenStreetMap", "url": o["osm_url"]}],
          "emails": [o["email"]] if o["email"] else [], "people": [], "founded_year": None} for o in extra["osm"]],
    ]
    counts = {"Google Maps": len(maps), "BBB": len(extra["bbb"]), "OpenStreetMap": len(extra["osm"])}
    if "Google Maps" in failed and not any(lists[1:]):
        raise gmaps.MapsError(failed["Google Maps"])
    # Take turns between the sources so each of them adds companies, Google Maps first
    longest = max(len(x) for x in lists)
    merged = [x[i] for i in range(longest) for x in lists if i < len(x)]
    return merged, counts


def _merge_into(have: dict, p: dict) -> None:
    """The same company found by another source: keep its links, emails and people too"""
    have["sources"] += [x for x in p["sources"] if x["label"] not in {s["label"] for s in have["sources"]}]
    have["emails"] += [e for e in p["emails"] if e not in have["emails"]]
    have["people"] += [x for x in p["people"] if x["name"].lower() not in {y["name"].lower() for y in have["people"]}]
    for k in ("phone", "address", "founded_year"):
        have[k] = have.get(k) or p.get(k)


def _with_extras(site: website.SiteData, domain: str, extra: dict) -> website.SiteData:
    """Emails Google Maps collected and people BBB names, added to what the website itself says"""
    for e in extra.get("emails") or []:
        host = e.split("@")[-1]
        if e not in site.emails and (website._same_site(host, domain) or host in mailcheck.FREE_MAIL):
            site.emails.append(e)
    known = {p["name"].lower() for p in site.people}
    site.people += [p for p in extra.get("people") or [] if p["name"].lower() not in known]
    site.founded_year = site.founded_year or extra.get("founded_year")
    return site


def _from_directory(f: dict, limit: int, uid: str, skip: list[str], run: "_Run") -> tuple[list[dict], dict]:
    """The directory the user pasted, in the same shape as the Google Maps places. Companies already saved, or on the
    skip list, don't count toward the limit, so the directory is walked until there are `limit` new ones."""
    url, name = f["directory_url"], listings.site(f["directory_url"])
    run.step("find", "running", f"Opening {name}")
    run.log(f"Reading the directory {url}")
    known = store.known_domains(uid)
    found, stats = listings.collect(
        url, limit, skip=lambda d: d in known or website.skipped(d, skip),
        progress=lambda pages, n: (run.step("find", "running", f"{pages} page{'s' if pages > 1 else ''} read, {n} new with a website"),
                                   run.count(found=n)),
        note=lambda text: run.log(f"{name}: {text}"), stop=run.stopped)
    run.log(f"{name}: {stats['pages']} page(s) read, {stats['profiles']} company pages opened")
    places = [{"name": c["name"], "website": c["domain"], "phone": c["phone"] or None, "address": c["address"] or None,
               "rating": None, "reviews": None, "category": "", "emails": c["emails"], "people": [], "founded_year": None,
               "sources": [{"label": name, "url": c["url"]}], "city": c["city"], "state": state_name(c["state"]) or None}
              for c in found]
    return places, {name: stats["listed"]}


def _search(row: dict) -> None:
    if row.get("mode") == "bulk":
        return _bulk(row)
    run, f, uid = _Run(row), row["filters"], row["user_id"]
    try:
        settings = store.get_settings(uid)
        smart = row.get("mode") == "smart"
        limit = int(f.get("limit") or 20)
        left = [] if smart else (_db().table(store.COMPANIES).select("*").eq("agent_run_id", run.id)
                                 .eq("status", "enriching").order("created_at").execute().data)
        before = 0
        if left:
            # The server restarted while this run was reading websites: carry on with the ones still to read
            saved, picked = left, []
            before = int(run.counts.get("read") or 0)
            run.log(f"Picking up where it stopped: {len(left)} websites still to read")
        else:
            skip = list(settings.get("skip_sites") or []) + list(ALWAYS_SKIP)
            if f.get("source") == "directory":
                places, counts = _from_directory(f, limit, uid, skip, run)
            elif smart:
                run.step("find", "running", f"Searching “{_query(f)}”")
                run.log(f"Searching Google Maps for “{_query(f)}”")
                maps = gmaps.search(_queries(f, limit), limit)  # a big run asks Maps a few similar searches
                places = [{**p, "sources": [{"label": "Google Maps", "url": p["maps_url"]}], "people": [], "founded_year": None}
                          for p in maps]
                counts = {"Google Maps": len(maps)}
            else:
                run.step("find", "running", f"Searching “{_query(f)}”")
                more = len(_queries(f, limit)) - 1
                run.log(f"Searching Google Maps, BBB and OpenStreetMap for “{_query(f)}”"
                        + (f" and {more} similar search{'es' if more > 1 else ''}" if more else ""))
                places, counts = _find(f, limit, run)
            if run.stopped():
                return
            known, picked, by_domain = store.known_domains(uid), [], {}
            for p in places:
                d = website.clean_domain(p["website"])
                if not d or not website.valid_domain(d) or website.skipped(d, skip) or "association" in (p["category"] or "").lower():
                    continue
                if d in known:
                    continue
                if d in by_domain:
                    _merge_into(by_domain[d], p)
                    continue
                by_domain[d] = {**p, "domain": d}
                picked.append(by_domain[d])
            picked = picked[:limit]
            found = ", ".join(f"{k} {n}" for k, n in counts.items())
            run.log(f"Found on {found}: {len(picked)} are new and have a website", found=len(places), new=len(picked),
                    sources=counts)
            run.step("find", "done", f"{found}: {len(picked)} new with a website")
            if not picked:
                for s in run.steps[1:]:
                    run.step(s["id"], "done", "Nothing new to do")
                _save(run.id, {"status": "done", "finished_at": _now().isoformat()})
                return

            run.step("save", "running")
            rows = []
            for p in picked:
                # A directory says where each company is; a city search puts them all in the searched place
                r = store.company_row(uid, {"name": p["name"], "website": p["domain"], "country": f["country"],
                                            "state": p.get("state") or f.get("state"), "city": p.get("city") or f.get("city") or "",
                                            "company_type": f["company_type"]}, "search")
                # With enrichment the company waits in the normal queue ("queued") and the lead finder loop runs its 8 steps
                r.update(status="queued" if smart else "enriching", phone=p["phone"], address=p["address"], agent_run_id=run.id,
                         rating=round(p["rating"], 1) if p["rating"] else None, reviews=p["reviews"],
                         sources=[x for x in p["sources"] if x.get("url")])
                rows.append(r)
            with _save_lock:
                # Another run may have saved some of these while this one was searching
                known = store.known_domains(uid)
                taken = [r for r in rows if r["domain"] in known]
                rows = [r for r in rows if r["domain"] not in known]
                saved = [x for i in range(0, len(rows), 200) for x in _db().table(store.COMPANIES).insert(rows[i:i + 200]).execute().data]
            if taken:
                run.log(f"{len(taken)} compan{'y was' if len(taken) == 1 else 'ies were'} just saved by another agent run, so skipped")
            run.step("save", "done", f"{len(saved)} companies saved")
            if not saved:
                for s in run.steps[2:]:
                    run.step(s["id"], "done", "Nothing new to do")
                _save(run.id, {"status": "done", "finished_at": _now().isoformat()})
                return

            if smart:
                run.log(f"{len(saved)} companies handed to enrichment: Hunter finds the owners, Reoon checks emails, the AI writes lines")
                run.step("enrich", "running", f"0 of {len(saved)} done")
                _save(run.id, {"status": "enriching"})
                return

        total = before + len(saved)
        run.step("read", "running", f"{before} of {total}")
        run.step("emails", "running")
        with_email = int(run.counts.get("emails") or 0) if before else 0
        extras = {p["domain"]: p for p in picked}
        with httpx.Client(follow_redirects=False) as client, Browser() as browser:
            for i, c in enumerate(saved, 1):
                if run.stopped():
                    return
                run.log(f"Reading {c['domain']} ({c['name']})", current=c["domain"])
                extra = extras.get(c["domain"]) or {}
                site = _with_extras(website.read_site(client, c["domain"], c["name"], c["city"], browser=browser), c["domain"], extra)
                if site.pages:
                    how_read = " with a real browser" if site.via_browser else ""
                    run.log(f"{c['domain']}: read {', '.join(site.pages)}{how_read}; {len(site.emails)} email(s), {len(site.people)} named person(s)")
                else:
                    run.log(f"{c['domain']}: couldn't read the website ({site.error})"
                            + (f"; {len(site.emails)} email(s), {len(site.people)} person(s) from the directories" if site.emails or site.people else ""))
                contact, how = _pick_contact(c, c["domain"], site)
                run.log(f"{c['domain']}: {contact['email'] + ' (' + how + ')' if contact else 'no email: ' + how}")
                if contact:
                    with_email += 1
                    store.replace_contacts(c, [{**contact, "linkedin": None, "personal_line": "", "selected": True}])
                store.update_company(c["id"], {
                    "status": "ready", "finished_at": store.now_iso(), "error": None,
                    "steps": _company_steps(c["domain"], site, contact, how,
                                            " and ".join(x["label"] for x in extra.get("sources") or []) or "Google Maps"),
                    "phone": c.get("phone") or (site.phones[0] if site.phones else None),
                    "socials": site.socials, "founded_year": site.founded_year, "technologies": site.technologies,
                })
                run.count(read=before + i, emails=with_email, current=None)
                run.step("read", "running", f"{before + i} of {total}")
                run.step("emails", "running", f"{with_email} found so far")
        run.step("read", "done", f"{total} websites read")
        run.step("emails", "done", f"{with_email} of {total} companies have an email")
        run.step("send", "running", "Starting")
        _save(run.id, {"status": "sending", "next_send_at": _now().isoformat()})
    except (gmaps.MapsError, listings.ListingError) as e:
        run.step("find", "failed", str(e))
        _save(run.id, {"status": "failed", "error": str(e), "finished_at": _now().isoformat()})
    except Exception as e:  # anything unexpected: the run fails with a plain message, the server carries on
        log.warning("agent run %s failed: %s: %s", run.id, type(e).__name__, e)
        _save(run.id, {"status": "failed", "error": "Something went wrong during this run. Try again.", "finished_at": _now().isoformat()})


# ---------- Step 5: send, one email per tick ----------

def render(settings: dict, company: dict, contact: dict, f: dict | None = None) -> tuple[str, str]:
    """The message written for this run (`f`, the run's filters) when it has one, else the agent message from Settings"""
    f = f or {}
    # Per-category message from Settings for this company's category, else the single agent message
    cm = (settings.get("category_messages") or {}).get(category_for(company)) or {}
    subject = (f.get("subject") or "").strip() or (cm.get("subject") or "").strip() or settings.get("agent_subject") or ""
    message = (f.get("message") or "").strip() or (cm.get("message") or "").strip() or settings.get("agent_message") or ""
    first = contact["name"].split()[0] if contact.get("title") != "Company email" else ""
    greeting = f"Hi {first}," if first else f"Hi {company['name']} team,"

    def fill(text: str) -> str:
        for key, value in (("greeting", greeting), ("company", company["name"]), ("first_name", first or "there"),
                           ("city", company.get("city") or "")):
            text = re.sub(r"\{\{\s*" + key + r"\s*\}\}", lambda _, v=value: v, text)
        return text

    return fill(subject), fill(message).strip()


def render_bulk(settings: dict, f: dict, company: dict, contact: dict) -> tuple[str, str]:
    """A recipient's bulk message: the run's own message when it has one, else this company's category message from
    Settings (from its name/type), else the single agent message. "Hi John," when the list named the person, else "Hi there,"."""
    named = contact.get("name") and "@" not in contact["name"]
    first = contact["name"].split()[0] if named else ""
    # The company name is real only when the list gave one; otherwise it was made from the domain, email or name
    has_company = company.get("name") not in (company.get("domain"), contact.get("email"), contact.get("name"))
    forced = (f.get("forced_category") or "").strip()
    cat = forced if forced else category_for(company)
    cm = (settings.get("category_messages") or {}).get(cat) or {}
    subject = (f.get("subject") or "").strip() or (cm.get("subject") or "").strip() or settings.get("agent_subject") or ""
    message = (f.get("message") or "").strip() or (cm.get("message") or "").strip() or settings.get("agent_message") or ""

    def fill(text: str) -> str:
        for key, value in (("greeting", f"Hi {first}," if first else "Hi there,"), ("first_name", first or "there"),
                           ("company", company["name"] if has_company else "your company")):
            text = re.sub(r"\{\{\s*" + key + r"\s*\}\}", lambda _, v=value: v, text)
        return text

    return fill(subject), fill(message).strip()


def _sent_today(user_id: str) -> int:
    midnight = _now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    res = _db().table(store.CONTACTS).select("id", count="exact").eq("user_id", user_id).gte("sent_at", midnight).execute()
    return res.count or 0


def _emailed_before(user_id: str, email: str) -> bool:
    return bool(_db().table(store.CONTACTS).select("id").eq("user_id", user_id).eq("email", email)
                .not_.is_("sent_at", "null").limit(1).execute().data)


# Cross-user cooldown: don't burn a prospect by letting two tenants email them within this window
_GLOBAL_COOLDOWN_DAYS = 30


def _emailed_recently_anywhere(email: str) -> bool:
    cutoff = (_now() - timedelta(days=_GLOBAL_COOLDOWN_DAYS)).isoformat()
    return bool(_db().table(store.CONTACTS).select("id").eq("email", email)
                .gte("sent_at", cutoff).limit(1).execute().data)


_NDR_ADDR = re.compile(r"(?:Final|Original)-Recipient:[^;\n]*;\s*([^\s<>,;]+)", re.I)
# Priority used to decide whether to overwrite an existing mail_status (keeps tracking.py as the source of truth)
_MAIL_PRIORITY = {"delivered": 1, "bounced": 2, "opened": 3, "clicked": 4}


def _bounces_since(mb: dict, since: datetime, uid: str | None = None) -> int:
    """Count bounce NDRs in INBOX since `since`. When `uid` is given, also mark the failed recipients
    as mail_status='bounced' so the dashboard shows them without needing Elastic."""
    try:
        with mailbox._imap(mb) as m:
            m.select("INBOX", readonly=True)
            day = since.strftime("%d-%b-%Y")
            total = 0
            addrs: set[str] = set()
            for sender in ("mailer-daemon", "postmaster"):
                _, data = m.search(None, "SINCE", day, "FROM", sender)
                nums = data[0].split() if data and data[0] else []
                total += len(nums)
                if not uid:
                    continue
                for num in nums:
                    try:
                        _, raw = m.fetch(num, "(BODY.PEEK[])")
                        body = raw[0][1] if raw and raw[0] else b""
                        text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else ""
                        for mt in _NDR_ADDR.finditer(text):
                            addrs.add(mt.group(1).strip().lower().rstrip(".,;>"))
                    except Exception:
                        continue
            if uid and addrs:
                db = _db()
                rows = (db.table(store.CONTACTS).select("id, mail_status").eq("user_id", uid)
                        .in_("email", list(addrs)).execute().data) or []
                for c in rows:
                    cur = (c.get("mail_status") or "")
                    if _MAIL_PRIORITY["bounced"] > _MAIL_PRIORITY.get(cur, 0):
                        db.table(store.CONTACTS).update({"mail_status": "bounced"}).eq("id", c["id"]).execute()
            return total
    except Exception:
        return 0


def _add_log(counts: dict, text: str) -> None:
    counts["log"] = (counts.get("log") or [])[-39:] + [{"t": _now().isoformat(), "text": text}]


def _finish(run: dict, status: str, note: str, error: str | None = None) -> None:
    steps = run.get("steps") or new_steps()
    for s in steps:
        if s["id"] == "send":
            s["state"], s["note"] = ("done" if status == "done" else "failed"), note
    _save(run["id"], {"status": status, "steps": steps, "error": error, "finished_at": _now().isoformat()})


def _send_one(run: dict) -> int | None:
    """Seconds until the mailbox may send again when an email went out (or was tried), else None"""
    uid, rid = run["user_id"], run["id"]
    mb = mailbox.load(uid)
    if not mb:
        return _finish(run, "failed", "No mailbox connected", "Connect your mailbox in Settings, then start a new run.")
    settings = store.get_settings(uid)
    test = mailbox.is_test(mb)
    counts, processed = dict(run.get("counts") or {}), list(run.get("processed") or [])
    steps = run.get("steps") or new_steps()

    def set_send_note(note: str):
        for s in steps:
            if s["id"] == "send":
                s["state"], s["note"] = "running", note

    if not test and _sent_today(uid) >= int(settings.get("emails_per_day") or 30):
        tomorrow = (_now() + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        set_send_note(f"Today's limit of {settings.get('emails_per_day')} emails is reached: the rest go tomorrow")
        return _save(rid, {"status": "waiting", "steps": steps, "next_send_at": tomorrow.isoformat()})

    companies = (_db().table(store.COMPANIES).select(f"*, {store.CONTACTS}(*)").eq("user_id", uid).eq("agent_run_id", rid)
                 .order("created_at").execute().data)
    todo = [(c, p) for c in companies for p in (c.get(store.CONTACTS) or [])
            if p.get("selected") and p.get("email") and not p.get("sent_at") and p["id"] not in processed]
    if not todo:
        sent = counts.get("sent", 0)
        return _finish(run, "done", f"{sent} email{'' if sent == 1 else 's'} sent{' (test mode: all to you)' if test else ''}")
    # Per-run send cap: agent kept finding leads, but only the first N get emailed; the rest stay for CSV export.
    email_limit = int((run.get("filters") or {}).get("email_limit") or 0)
    if email_limit and counts.get("sent", 0) >= email_limit:
        counts["remaining"] = len(todo)
        _save(rid, {"counts": counts})
        return _finish(run, "done", f"Send cap reached ({email_limit}); {len(todo)} unsent contact{'' if len(todo) == 1 else 's'} kept for CSV")
    company, contact = todo[0]
    processed.append(contact["id"])

    # Last look before sending: a "person" whose name is a heading ("EMPLOYEE- STORIES") is not someone to write to
    if run.get("mode") != "bulk" and contact.get("title") != "Company email" and not website.looks_like_person(contact.get("name") or ""):
        store.update_contact(uid, contact["id"], {"send_error": "Skipped: this doesn't look like a real person's name", "selected": False})
        counts["skipped"] = counts.get("skipped", 0) + 1
        _add_log(counts, f"Skipped {contact['email']}: “{contact.get('name')}” isn't a real person")
        return _save(rid, {"processed": processed, "counts": counts})

    if not test and _emailed_before(uid, contact["email"]):
        store.update_contact(uid, contact["id"], {"send_error": "Already emailed before"})
        counts["skipped"] = counts.get("skipped", 0) + 1
        _add_log(counts, f"Skipped {contact['email']}: already emailed before")
        return _save(rid, {"processed": processed, "counts": counts})

    if not test and _emailed_recently_anywhere(contact["email"]):
        store.update_contact(uid, contact["id"], {"send_error": "Already contacted recently by another user"})
        counts["skipped"] = counts.get("skipped", 0) + 1
        _add_log(counts, f"Skipped {contact['email']}: already contacted recently by another user")
        return _save(rid, {"processed": processed, "counts": counts})

    # With enrichment it is the message written for this run (else "Your email") with the person's personal line; bulk, the message written for this run;
    # without enrichment, the message written for this run or else the agent message
    mode = run.get("mode")
    written = {k: v for k in ("subject", "message") if (v := (run.get("filters") or {}).get(k, "").strip())}
    subject, body = (mailbox.render(settings, company, contact, written) if mode == "smart"
                     else render_bulk(settings, run["filters"], company, contact) if mode == "bulk"
                     else render(settings, company, contact, run.get("filters")))
    cid = contact["id"]
    if test:
        note = f"TEST MODE: with test mode off, this email goes to {contact['name']} <{contact['email']}>.\n\n"
        msg = mailbox.build(mb, mailbox.test_address(mb), mb.get("from_name") or "", f"[Test] {subject}", note + body, contact_id=cid)
    else:
        to_name = contact["name"] if contact.get("title") != "Company email" and "@" not in (contact.get("name") or "") else ""
        msg = mailbox.build(mb, contact["email"], to_name, subject, body, contact_id=cid)
    try:
        error = mailbox.send(mb, [msg], copy_to_sent=not test)[0]
    except mailbox.MailboxError as e:
        return _finish(run, "failed", "Your mailbox couldn't send", str(e))

    if error:
        store.update_contact(uid, contact["id"], {"send_error": error})
        counts["failed"] = counts.get("failed", 0) + 1
        _add_log(counts, f"Not sent to {contact['email']}: {error}")
    else:
        counts["sent"] = counts.get("sent", 0) + 1
        _add_log(counts, f"Test email for {company['name']} ({contact['email']}) sent to you" if test
                 else f"Sent to {contact['email']} ({company['name']})")
        stamp = store.now_iso()
        extra = {"sent_to": mailbox.test_address(mb)} if test else {"sent_to": None}
        # mark delivered on SMTP success so the dashboard shows it immediately — tracking.py upgrades to opened/clicked when the pixel/redirect fires
        store.update_contact(uid, contact["id"], {"sent_at": stamp, "approved_at": stamp, "send_error": None,
                                                  "message_id": msg["Message-ID"], "mail_status": "delivered", **extra})
        store.update_company(company["id"], {"status": "approved"})
    left = len(todo) - 1
    set_send_note(f"{counts.get('sent', 0)} sent, {left} to go" + (" (test mode: all to you)" if test else ""))
    gap = random.randint(*(TEST_GAP if test else REAL_GAP))
    patch = {"processed": processed, "counts": counts, "steps": steps, "next_send_at": (_now() + timedelta(seconds=gap)).isoformat()}

    if not test and counts.get("sent", 0) % 5 == 0:
        started = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        # Pass uid so failed recipients get mail_status='bounced' at the same time as the stop check
        if _bounces_since(mb, started, uid=uid) >= BOUNCE_LIMIT:
            _save(rid, patch)
            _finish({**run, "steps": steps}, "stopped", "Stopped: several emails bounced",
                    f"{BOUNCE_LIMIT} or more emails bounced, so the run stopped to protect your mailbox. Check your inbox.")
            return gap
    _save(rid, patch)
    return gap


# ---------- The loop's tick ----------

def recover() -> None:
    """After a restart a search that was cut off starts again (companies already saved are skipped); one cut off while
    reading websites carries on with the companies it hadn't read yet. Any other company left half-read by a run without
    enrichment is marked ready as it is, so it never falls into the enrichment queue and spends credits. (With
    enrichment, the lead finder loop recovers its own companies.)"""
    resuming = set()
    for r in _db().table(RUNS).select("id,mode,filters").eq("status", "running").execute().data:
        left = (_db().table(store.COMPANIES).select("id").eq("agent_run_id", r["id"]).eq("status", "enriching").limit(1)
                .execute().data) if r.get("mode") == "fast" else []
        if left:  # cut off while reading websites: it carries on with the rest, keeping what it already did
            resuming.add(r["id"])
            _save(r["id"], {"status": "queued"})
        else:
            _save(r["id"], {"status": "queued", "steps": new_steps(r.get("mode") or "fast", (r.get("filters") or {}).get("source")),
                            "counts": {}})
    fast = [r["id"] for r in _db().table(RUNS).select("id").eq("mode", "fast").order("created_at", desc=True).limit(50).execute().data
            if r["id"] not in resuming]
    if fast:
        (_db().table(store.COMPANIES).update({"status": "ready", "finished_at": store.now_iso()})
         .eq("status", "enriching").in_("agent_run_id", fast).execute())


def _follow_enrichment(run: dict) -> None:
    """With enrichment: watch the lead finder loop work through this run's companies, then start sending"""
    cos = (_db().table(store.COMPANIES).select(f"name,domain,status, {store.CONTACTS}(email,email_status,selected)")
           .eq("agent_run_id", run["id"]).execute().data)
    total = len(cos)
    done = [c for c in cos if c["status"] in ("ready", "approved", "failed")]
    people = [p for c in done for p in (c.get(store.CONTACTS) or [])]
    picked = [p for p in people if p.get("selected") and p.get("email")]
    counts = dict(run.get("counts") or {})
    steps = run.get("steps") or new_steps("smart")
    if len(done) != counts.get("read"):
        for c in done:
            if c["domain"] not in (counts.get("done_domains") or []):
                found = [p for p in (c.get(store.CONTACTS) or []) if p.get("selected") and p.get("email")]
                tag = lambda p: f"{p['email']} ({'verified' if p['email_status'] == 'valid' else 'risky, catch-all'})"  # noqa: E731
                _add_log(counts, f"{c['domain']}: " + (f"picked {', '.join(tag(p) for p in found[:3])}"
                                                       if found else "no usable email" if c["status"] != "failed" else "couldn't finish"))
                counts["done_domains"] = (counts.get("done_domains") or []) + [c["domain"]]
    working = next((c["domain"] for c in cos if c["status"] == "enriching"), None)
    counts.update(read=len(done), people=len(people), emails=len(picked), current=working)
    for s in steps:
        if s["id"] == "enrich":
            s["note"] = f"{len(done)} of {total} done, {len(picked)} email{'' if len(picked) == 1 else 's'} picked"
            if len(done) == total:
                s["state"] = "done"
    patch = {"counts": counts, "steps": steps}
    if len(done) == total:
        patch.update(status="sending", next_send_at=_now().isoformat())
        for s in steps:
            if s["id"] == "send":
                s["state"], s["note"] = "running", "Starting"
    _save(run["id"], patch)


def _start_queued() -> None:
    """Fill every free scan slot with the oldest queued runs. Bulk runs don't launch browsers
    (just email checks + send), so they always start regardless of MAX_PARALLEL_SCANS."""
    _threads[:] = [t for t in _threads if t.is_alive()]
    free = max(1, config.MAX_PARALLEL_SCANS) - sum(1 for t in _threads if not t.name.endswith("-bulk"))
    for row in _db().table(RUNS).select("*").eq("status", "queued").order("created_at").execute().data:
        is_bulk = row.get("mode") == "bulk"
        if not is_bulk and free <= 0:
            continue
        claimed = (_db().table(RUNS).update({"status": "running", "updated_at": _now().isoformat()})
                   .eq("id", row["id"]).eq("status", "queued").execute().data)
        if claimed:
            tag = "-bulk" if is_bulk else ""
            t = threading.Thread(target=_search, args=(claimed[0],), name=f"agent-search-{row['id']}{tag}", daemon=True)
            t.start()
            _threads.append(t)
            if not is_bulk:
                free -= 1


def tick() -> None:
    for run in _db().table(RUNS).select("*").eq("status", "enriching").execute().data:
        try:
            _follow_enrichment(run)
        except Exception as e:
            log.warning("agent run %s couldn't follow enrichment: %s: %s", run["id"], type(e).__name__, e)
    _start_queued()
    due = (_db().table(RUNS).select("*").in_("status", ["sending", "waiting"]).lte("next_send_at", _now().isoformat())
           .order("next_send_at").limit(50).execute().data)
    for run in due:
        uid = run["user_id"]
        if _now() < _next_send.get(uid, datetime.min.replace(tzinfo=timezone.utc)):
            continue  # another of this user's runs just sent: each mailbox keeps one email per gap
        try:
            if run["status"] == "waiting":
                _save(run["id"], {"status": "sending"})
            gap = _send_one(run)
            if gap:
                _next_send[uid] = _now() + timedelta(seconds=gap)
        except Exception as e:
            log.warning("agent run %s couldn't send: %s: %s", run["id"], type(e).__name__, e)
            _save(run["id"], {"next_send_at": (_now() + timedelta(minutes=2)).isoformat()})
