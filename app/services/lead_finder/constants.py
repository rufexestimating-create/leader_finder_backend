"""The lists Lead Finder uses, kept the same as frontend/src/lib/leadFinder.ts so the form, the API and the engine agree."""

STEP_IDS = ("website", "cache", "read", "extract", "people", "emails", "verify", "line")
STATUSES = ("queued", "enriching", "ready", "approved", "failed")
SOURCES = ("manual", "search", "csv")
SIZES = ("1-10", "11-50", "51-100", "101-200", "201-500", "501-1000", "1000+")
PRIORITIES = ("high", "medium", "low")
EMAIL_STATUSES = ("valid", "catch_all", "invalid", "unknown", "none")

# id -> label, US industry codes (NAICS), job titles worth emailing (best first)
COMPANY_TYPES: dict[str, dict] = {
    "gc": {"label": "General contractor", "naics": ["236"], "roles": ["Owner", "President", "Estimator", "Preconstruction Manager", "Project Manager"]},
    "commercial_contractor": {"label": "Commercial contractor", "naics": ["236220"], "roles": ["Owner", "President", "Estimator", "Preconstruction Manager"]},
    "residential_contractor": {"label": "Residential contractor", "naics": ["236118"], "roles": ["Owner", "President", "Project Manager"]},
    "adu_builder": {"label": "ADU builder", "naics": ["236118"], "roles": ["Owner", "Founder", "Project Manager"]},
    "pool_contractor": {"label": "Pool contractor", "naics": ["238990"], "roles": ["Owner", "President", "Sales Manager"]},
    "landscape_contractor": {"label": "Landscape contractor", "naics": ["561730"], "roles": ["Owner", "President", "Design Manager"]},
    "outdoor_contractor": {"label": "Outdoor contractor", "naics": ["238990"], "roles": ["Owner", "President", "Sales Manager"]},
    "sub": {"label": "Subcontractor", "naics": ["238"], "roles": ["Owner", "Estimator", "Operations Manager"]},
    "design_build": {"label": "Design-build firm", "naics": ["236"], "roles": ["Owner", "President", "Preconstruction Manager", "Design Director"]},
    "cm": {"label": "Construction manager", "naics": ["236"], "roles": ["President", "Preconstruction Manager", "Project Executive"]},
    "developer": {"label": "Developer", "naics": [], "roles": ["Owner", "Development Manager", "Director of Development"]},
    "home_builder": {"label": "Home builder", "naics": ["236115", "236117"], "roles": ["Owner", "Sales Manager", "Construction Manager"]},
    "remodeler": {"label": "Remodeler", "naics": ["236118"], "roles": ["Owner", "Sales Manager", "Project Manager"]},
    "architect": {"label": "Architect", "naics": ["541310"], "roles": ["Principal", "Partner", "Project Architect"]},
    "architectural_firm": {"label": "Architectural firm", "naics": ["541310"], "roles": ["Principal", "Partner", "Managing Director"]},
    "engineer": {"label": "Engineer", "naics": ["541330"], "roles": ["Principal", "Partner", "Project Engineer"]},
    "structural_engineering": {"label": "Structural engineering firm", "naics": ["541330"], "roles": ["Principal", "Partner", "Structural Engineer"]},
    "interior": {"label": "Interior designer", "naics": ["541410"], "roles": ["Principal", "Founder", "Senior Designer"]},
    "supplier": {"label": "Supplier / manufacturer", "naics": [], "roles": ["Owner", "Sales Manager", "Business Development"]},
    "other": {"label": "Other", "naics": [], "roles": []},
}

# Subcontractor trades: id -> (label, NAICS)
TRADES: dict[str, tuple[str, str]] = {
    "electrical": ("Electrical", "238210"),
    "plumbing": ("Plumbing", "238220"),
    "hvac": ("HVAC", "238220"),
    "concrete": ("Concrete", "238110"),
    "framing": ("Framing", "238130"),
    "masonry": ("Masonry", "238140"),
    "steel": ("Steel / metal", "238120"),
    "glazing": ("Glass & windows", "238150"),
    "roofing": ("Roofing", "238160"),
    "drywall": ("Drywall & insulation", "238310"),
    "painting": ("Painting", "238320"),
    "flooring": ("Flooring", "238330"),
    "tile": ("Tile & stone", "238340"),
    "carpentry": ("Finish carpentry", "238350"),
    "sitework": ("Excavation & demolition", "238910"),
    "fire": ("Fire protection", "238220"),
    "solar": ("Solar", "238210"),
    "landscaping": ("Landscaping", "561730"),
}

# Message categories for "without enrichment": id -> label + name/domain keywords used to auto-detect a
# scraped website's category, so each company gets its own category's message from Settings.
# Order matters: more specific categories are checked first (structural before engineering, pool before builder).
MESSAGE_CATEGORIES: dict[str, dict] = {
    "structural_engineering": {"label": "Structural Engineering Firms", "keywords": ["structural eng", "structural"]},
    "engineering_firm": {"label": "Engineering Firms", "keywords": ["engineering", "engineers", "engineer"]},
    "architectural_firm": {"label": "Architectural Firms", "keywords": ["architectural"]},
    "architect": {"label": "Architects", "keywords": ["architect"]},
    "design_build": {"label": "Design-Build Firms", "keywords": ["design-build", "design build", "designbuild"]},
    "adu_builder": {"label": "ADU Builders", "keywords": ["adu", "accessory dwelling", "granny flat", "casita"]},
    "pool_contractor": {"label": "Pool Contractors", "keywords": ["pool", "spa"]},
    "landscape_contractor": {"label": "Landscape Contractors", "keywords": ["landscape", "landscaping", "lawn", "nursery"]},
    "outdoor_contractor": {"label": "Outdoor Contractors", "keywords": ["outdoor", "patio", "deck", "hardscape", "pergola", "fence"]},
    "home_builder": {"label": "Home Builders", "keywords": ["home builder", "homebuilder", "custom home", "new home", "homes"]},
    "commercial_contractor": {"label": "Commercial Contractors", "keywords": ["commercial"]},
    "residential_contractor": {"label": "Residential Contractors", "keywords": ["residential"]},
    "general_contractor": {"label": "General Contractors", "keywords": ["general contractor", "general construction", "builders", "building", "construction", "contractor", "contracting"]},
}
# Fallback when nothing matches
DEFAULT_CATEGORY = "general_contractor"


def detect_category(name: str | None, domain: str | None = None) -> str:
    """Best-guess message category for a scraped company from its name (and domain). Falls back to general_contractor."""
    hay = f"{name or ''} {domain or ''}".lower()
    for cid, c in MESSAGE_CATEGORIES.items():
        if any(kw in hay for kw in c["keywords"]):
            return cid
    return DEFAULT_CATEGORY


# Form "Kind of company" (COMPANY_TYPES) -> message category, where they line up. Unmapped types fall to name detection.
CATEGORY_FOR_TYPE = {
    "gc": "general_contractor", "home_builder": "home_builder", "architect": "architect",
    "design_build": "design_build", "engineer": "engineering_firm",
    **{c: c for c in ("commercial_contractor", "residential_contractor", "adu_builder", "pool_contractor",
                      "landscape_contractor", "outdoor_contractor", "architectural_firm", "structural_engineering")},
}


def category_for(company: dict) -> str:
    """The message category to send a company: its selected type when that maps to one, else guessed from its name."""
    ct = company.get("company_type")
    return CATEGORY_FOR_TYPE.get(ct) if ct in CATEGORY_FOR_TYPE else detect_category(company.get("name"), company.get("domain"))


def smart_template(settings: dict, company: dict, written: dict | None = None) -> tuple[str, str]:
    """With enrichment, the subject and message the AI tailors for a company: the run's own message, else this company's
    category message from Settings, else the "Your email" message."""
    written = written or {}
    cm = (settings.get("category_messages") or {}).get(category_for(company)) or {}
    use_cat = bool((cm.get("message") or "").strip())
    subject = (written.get("subject") or "").strip() or (use_cat and (cm.get("subject") or "").strip()) or settings.get("subject") or ""
    message = (written.get("message") or "").strip() or (use_cat and cm["message"].strip()) or settings.get("message") or ""
    return subject, message


US_NAMES = {"united states", "united states of america", "usa", "us", "u.s.", "u.s.a."}
# Two-letter codes for Serper's `gl` (which country's Google to search)
COUNTRY_CODES = {
    "united states": "us", "united states of america": "us", "usa": "us", "us": "us",
    "canada": "ca", "united kingdom": "gb", "uk": "gb", "pakistan": "pk",
    "united arab emirates": "ae", "uae": "ae", "saudi arabia": "sa",
    "india": "in", "australia": "au", "germany": "de", "france": "fr", "ireland": "ie", "qatar": "qa", "new zealand": "nz",
}

DEFAULT_ROLES: dict[str, list[str]] = {
    "default": ["Owner", "Founder", "CEO", "Managing Director", "Principal"],
    **{tid: t["roles"] for tid, t in COMPANY_TYPES.items() if t["roles"]},
}

# Never a company's own website, even when Settings lists nothing: directories, maps, review and social sites
ALWAYS_SKIP = (
    "linkedin.com", "facebook.com", "instagram.com", "twitter.com", "x.com", "youtube.com", "tiktok.com", "pinterest.com",
    "yelp.com", "yellowpages.com", "bbb.org", "mapquest.com", "angi.com", "angieslist.com", "houzz.com", "homeadvisor.com",
    "thumbtack.com", "buildzoom.com", "manta.com", "dnb.com", "zoominfo.com", "crunchbase.com", "bloomberg.com",
    "glassdoor.com", "indeed.com", "wikipedia.org", "google.com", "apple.com", "bing.com", "zameen.com", "olx.com.pk",
)

DEFAULT_TEMPLATES = [
    {"id": "t1", "text": "Saw {{company}}'s {{rating}}★ rating from {{reviews}} reviews on Google. That's a lot of happy clients.", "enabled": True},
    {"id": "t2", "text": "Noticed {{company}} has been working in {{city}} since {{founded_year}}.", "enabled": True},
    {"id": "t3", "text": "I've been talking to a few {{industry}} firms in {{city}} lately.", "enabled": True},
    # Your own opening line, used when nothing more personal was found
    {"id": "g1", "text": "I have noticed that you do a lot of projects.", "enabled": True},
]

DEFAULT_SETTINGS = {
    "roles": DEFAULT_ROLES,
    "skip_sites": ["linkedin.com", "facebook.com", "instagram.com", "yelp.com", "yellowpages.com", "houzz.com", "angi.com", "zameen.com"],
    "templates": DEFAULT_TEMPLATES,
    # The team's own generic message (the one their campaigns send). {{personal_line}} replaces its opening sentence with
    # one written for each company from what was found about it.
    "subject": "Drafting support for {{company}}",
    "message": (
        "Hi {{first_name}},\n\n{{personal_line}}\n\nIf your team could use extra drafting capacity, we can assist with revisions, "
        "updated plans, and city comment responses, helping accelerate approvals while reducing the burden on your internal staff. "
        "We specialize in permit-ready plans, drafting, and permit support with a proven track record of helping projects move "
        "smoothly from submission to approval.\n\nGary | Design Head\nCADTRI | (737) 237-2736"
    ),
    "daily_limit": 50,
    "at_once": 2,
    # The agent's message when nothing is looked up ("without enrichment"). {{greeting}} is "Hi Alfonso," when the
    # website names someone, else "Hi CTC Contractors team,".
    "agent_subject": "Drafting support for {{company}}",
    "agent_message": (
        "{{greeting}}\n\nMany of your clients need expert permit plans and drafting services, while our clients often need "
        "trusted contractors. We specialize in permit-ready plans, drafting, and renderings, with years of experience and a "
        "proven track record of successful projects. We can provide work samples and client references upon request. In "
        "return, we will refer construction opportunities to your company and offer referral fees for every successful "
        "referral and creating new business opportunities for both of us.\n\nGary | Design Head\nCADTRI | (737) 237-2736"
    ),
    "emails_per_day": 30,
    # "without enrichment" per-category messages: { category_id: {"subject": "...", "message": "..."} }.
    # Empty by default; each category falls back to agent_subject / agent_message until the user writes one.
    "category_messages": {},
    "tools": {"hunter": True, "serper": True, "verifier": True, "places": True, "ai": True,
              "apollo": True, "gplaces": True, "openai": True, "pdl": True},
}


# The placeholder message saved before the real one was set: a saved copy of it is replaced by the defaults
OLD_PLACEHOLDER = "[Say in one or two lines what you offer and why it helps them.]"


def is_us(country: str | None) -> bool:
    return (country or "").strip().lower() in US_NAMES


def country_code(country: str | None) -> str | None:
    return COUNTRY_CODES.get((country or "").strip().lower())


def type_label(company_type: str | None) -> str:
    return COMPANY_TYPES.get(company_type or "", {}).get("label", "")


def naics_for(company_type: str | None, trades: list[str]) -> list[str]:
    """US industry codes for a company type and its trades. A subcontractor with trades uses the trades' own codes."""
    from_trades = [TRADES[t][1] for t in trades if t in TRADES]
    from_type = [] if company_type == "sub" and from_trades else COMPANY_TYPES.get(company_type or "", {}).get("naics", [])
    return list(dict.fromkeys([*from_type, *from_trades]))


def roles_for(settings: dict, company_type: str | None) -> list[str]:
    """Who to look for at a company of this type: its own list in Settings, else the "any other company" list."""
    roles = settings.get("roles") or {}
    own = roles.get(company_type or "") if company_type else None
    return own or roles.get("default") or DEFAULT_ROLES["default"]
