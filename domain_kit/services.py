from django.contrib.auth.models import Group

from .models import (
    MODULE_CHOICES,
    Address,
    AssetItem,
    Category,
    Document,
    DomainGroupPermission,
    DomainModuleSettings,
    Person,
    Role,
    Status,
    Unit,
)

LEVEL_RANK = {"none": 0, "read": 1, "write": 2}
ALL_MODULES = [k for k, _ in MODULE_CHOICES]


def get_module_access(user, module_key: str) -> str:
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled(module_key):
        return "none"
    if not user or not getattr(user, "is_authenticated", False):
        return "none"
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return "write"

    group_ids = list(user.groups.values_list("id", flat=True))
    if not group_ids:
        # If no group rules exist in DB at all yet, allow write for authenticated users
        if not DomainGroupPermission.objects.exists():
            return "write"
        return "none"

    perms = list(
        DomainGroupPermission.objects.filter(group_id__in=group_ids, module_key=module_key).values_list(
            "access_level", flat=True
        )
    )
    if not perms:
        return "none"
    best = max(perms, key=lambda lvl: LEVEL_RANK.get(lvl, 0))
    return best


def get_user_module_map(user) -> dict:
    cached = getattr(user, "_domain_module_map_cache", None) if user is not None else None
    if isinstance(cached, dict):
        return cached
    solo = DomainModuleSettings.get_solo()
    is_auth = bool(user and getattr(user, "is_authenticated", False))
    is_admin = bool(is_auth and (getattr(user, "is_superuser", False) or getattr(user, "is_staff", False)))
    best_by_mod = {}
    has_any_rules = None
    group_ids = []
    if is_auth and not is_admin:
        group_ids = list(user.groups.values_list("id", flat=True))
        if group_ids:
            for mod_key, lvl in DomainGroupPermission.objects.filter(group_id__in=group_ids).values_list("module_key", "access_level"):
                prev = best_by_mod.get(mod_key, "none")
                if LEVEL_RANK.get(lvl, 0) > LEVEL_RANK.get(prev, 0):
                    best_by_mod[mod_key] = lvl
        else:
            has_any_rules = DomainGroupPermission.objects.exists()

    result = {}
    for key in ALL_MODULES:
        if not solo.is_module_enabled(key) or not is_auth:
            lvl = "none"
        elif is_admin:
            lvl = "write"
        elif not group_ids:
            lvl = "none" if has_any_rules else "write"
        else:
            lvl = best_by_mod.get(key, "none")
        result[key] = {
            "level": lvl,
            "can_read": LEVEL_RANK.get(lvl, 0) >= 1,
            "can_write": LEVEL_RANK.get(lvl, 0) >= 2,
        }
    if user is not None:
        try:
            setattr(user, "_domain_module_map_cache", result)
        except Exception:
            pass
    return result


EDITORIAL_GROUP_NAMES = ("Redakteur", "Leitung / Vorstand", "Vorstand")


def has_editorial_access(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    return user.groups.filter(name__in=EDITORIAL_GROUP_NAMES).exists()


def has_any_domain_access(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    if has_editorial_access(user):
        return True
    return any(get_module_access(user, key) != "none" for key in ALL_MODULES)


def ensure_group_permission_rows(db_alias: str = "default") -> int:
    created = 0
    for grp in Group.objects.using(db_alias).all():
        existing = set(
            DomainGroupPermission.objects.using(db_alias)
            .filter(group_id=grp.pk)
            .values_list("module_key", flat=True)
        )
        for mod_key in ALL_MODULES:
            if mod_key not in existing:
                DomainGroupPermission.objects.using(db_alias).get_or_create(
                    group_id=grp.pk,
                    module_key=mod_key,
                    defaults={"access_level": "none"},
                )
                created += 1
    return created


def seed_domain_defaults(db_alias: str = "default") -> dict:
    DomainModuleSettings.objects.using(db_alias).get_or_create(pk=1)

    # 1. Units
    default_units = [
        ("Stück", "Stk.", "count", 0, 10),
        ("Euro", "€", "currency", 2, 20),
        ("Stunden", "Std.", "time", 2, 30),
        ("Meter", "m", "length", 2, 40),
        ("Quadratmeter", "m²", "area", 2, 50),
        ("Liter", "l", "volume", 2, 60),
        ("Kilogramm", "kg", "weight", 2, 70),
        ("Prozent", "%", "other", 1, 80),
        ("Pauschal", "psch.", "other", 0, 90),
    ]
    for name, sym, dim, dec, pos in default_units:
        Unit.objects.using(db_alias).get_or_create(symbol=sym, defaults={"name": name, "dimension": dim, "decimals": dec, "position": pos})

    # 2. Status (ordered by position, NOT alphabetically)
    default_statuses = [
        ("Offen", "global", 1, "bi-circle", 10, False),
        ("Begonnen", "global", 2, "bi-play-circle", 20, False),
        ("In Prüfung", "global", 3, "bi-hourglass-split", 30, False),
        ("Erledigt", "global", 4, "bi-check-circle", 40, True),
        ("Fertig", "global", 4, "bi-check2-all", 50, True),
        ("Verspätet", "global", 5, "bi-clock-history", 60, False),
        ("Fehler", "global", 6, "bi-exclamation-octagon", 70, False),
        ("Zu groß", "global", 7, "bi-arrows-angle-expand", 80, False),
        ("Zu klein", "global", 8, "bi-arrows-angle-contract", 90, False),
        ("Archiviert", "global", 1, "bi-archive", 100, True),
    ]
    for name, scope, color, icon, pos, is_final in default_statuses:
        if not Status.objects.using(db_alias).filter(name=name, scope=scope).exists():
            Status.objects.using(db_alias).create(
                name=name,
                scope=scope,
                color_state=color,
                icon=icon,
                position=pos,
                is_final=is_final,
            )

    # 3. Categories by purpose
    default_categories = [
        ("Mitarbeiter", "person", "EMP", "1.0", 1, "bi-person-badge", 10),
        ("Gast", "person", "GUEST", "0.0", 2, "bi-person", 20),
        ("Personalverantwortlicher", "person", "HR", "2.0", 3, "bi-person-gear", 30),
        ("Dienstleister", "person", "VENDOR", "1.0", 4, "bi-briefcase", 40),
        ("Hauptadresse", "address", "MAIN", "", 1, "bi-house", 10),
        ("Standort / Büro", "address", "SITE", "", 2, "bi-building", 20),
        ("Lager", "address", "WAREHOUSE", "", 3, "bi-boxes", 30),
        ("Mietvertrag", "contract", "RENT", "monthly", 1, "bi-house-door", 10),
        ("Wartung & Support", "contract", "MAINT", "yearly", 2, "bi-tools", 20),
        ("Software-Lizenz", "contract", "LIC", "monthly", 3, "bi-key", 30),
        ("Versicherung", "contract", "INS", "yearly", 4, "bi-shield-check", 40),
        ("IT & Server", "inventory", "IT", "", 1, "bi-hdd-stack", 10),
        ("Werkzeug & Geräte", "inventory", "TOOL", "", 2, "bi-wrench-adjustable", 20),
        ("Möbel & Ausstattung", "inventory", "FURN", "", 3, "bi-lamp", 30),
        ("Fuhrpark", "inventory", "CAR", "", 4, "bi-car-front", 40),
        ("Girokonto", "account", "GIRO", "EUR", 1, "bi-bank", 10),
        ("Tagesgeld / Rücklagen", "account", "SAVE", "EUR", 2, "bi-piggy-bank", 20),
        ("Depot / Investment", "account", "DEPOT", "EUR", 3, "bi-graph-up-arrow", 30),
        ("Rechnung", "document", "INV", "", 1, "bi-receipt", 10),
        ("Vertragsdokument", "document", "DOC_CON", "", 2, "bi-file-earmark-text", 20),
        ("Nachweis / Beleg", "document", "PROOF", "", 3, "bi-file-earmark-check", 30),
    ]
    cat_map = {}
    for name, purpose, code, val, color, icon, pos in default_categories:
        cat, _ = Category.objects.using(db_alias).get_or_create(
            name=name,
            purpose=purpose,
            defaults={"code": code, "value": val, "color_state": color, "icon": icon, "position": pos},
        )
        cat_map[(purpose, name)] = cat

    # 4. Roles
    default_roles = [
        ("Mitarbeiter", cat_map.get(("person", "Mitarbeiter")), 1, 10, "Interne Mitarbeitende"),
        ("Gast", cat_map.get(("person", "Gast")), 2, 20, "Externe Gäste mit eingeschränktem Zugriff"),
        ("Personalverantwortlicher", cat_map.get(("person", "Personalverantwortlicher")), 3, 30, "HR & Personalleitung"),
        ("Ansprechpartner", cat_map.get(("person", "Dienstleister")), 4, 40, "Externer Kontakt"),
        ("Eigentümer", None, 5, 50, "Asset- oder Kontoeigentümer"),
    ]
    for name, cat, color, pos, desc in default_roles:
        Role.objects.using(db_alias).get_or_create(
            name=name,
            defaults={
                "category_id": cat.pk if cat else None,
                "color_state": color,
                "position": pos,
                "description": desc,
            },
        )

    # 5. Default Permission Groups (project-neutral + portal/editorial roles)
    group_matrices = {
        "Gast": {
            "master_data": "none",
            "persons": "read",
            "addresses": "read",
            "assets": "read",
            "contracts": "none",
            "inventory": "read",
            "accounts": "none",
            "documents": "read",
            "global_search": "read",
        },
        "Mitglied / Portal": {m: "none" for m in ALL_MODULES},
        "Redakteur": {
            "master_data": "none",
            "persons": "read",
            "addresses": "read",
            "assets": "none",
            "contracts": "none",
            "inventory": "none",
            "accounts": "none",
            "documents": "write",
            "global_search": "read",
        },
        "Buchhaltung / Kassierer": {
            "master_data": "none",
            "persons": "read",
            "addresses": "read",
            "assets": "read",
            "contracts": "write",
            "inventory": "none",
            "accounts": "write",
            "documents": "read",
            "global_search": "read",
        },
        "Mitarbeiter": {
            "master_data": "read",
            "persons": "read",
            "addresses": "write",
            "assets": "write",
            "contracts": "read",
            "inventory": "write",
            "accounts": "none",
            "documents": "write",
            "global_search": "read",
        },
        "Leitung / Vorstand": {m: "write" for m in ALL_MODULES},
        "Personalverantwortlicher": {
            m: "write" for m in ALL_MODULES
        },
    }
    for grp_name, rules in group_matrices.items():
        grp, _ = Group.objects.using(db_alias).get_or_create(name=grp_name)
        for mod_key, level in rules.items():
            DomainGroupPermission.objects.using(db_alias).get_or_create(
                group_id=grp.pk,
                module_key=mod_key,
                defaults={"access_level": level},
            )
    ensure_group_permission_rows(db_alias)

    return {
        "units": Unit.objects.using(db_alias).count(),
        "statuses": Status.objects.using(db_alias).count(),
        "categories": Category.objects.using(db_alias).count(),
        "roles": Role.objects.using(db_alias).count(),
        "groups": len(group_matrices),
    }


def count_module_data(module_key: str) -> int:
    if module_key == "persons":
        return Person.objects.count()
    if module_key == "addresses":
        return Address.objects.count()
    if module_key == "contracts":
        return AssetItem.objects.filter(asset_type="contract").count()
    if module_key == "inventory":
        return AssetItem.objects.filter(asset_type="inventory").count()
    if module_key == "accounts":
        return AssetItem.objects.filter(asset_type="account").count()
    if module_key == "assets":
        return AssetItem.objects.count()
    if module_key == "documents":
        return Document.objects.count()
    if module_key == "master_data":
        return Category.objects.count() + Unit.objects.count() + Status.objects.count() + Role.objects.count()
    return 0


def purge_module_data(module_key: str) -> int:
    if module_key == "persons":
        cnt, _ = Person.objects.all().delete()
        return cnt
    if module_key == "addresses":
        cnt, _ = Address.objects.all().delete()
        return cnt
    if module_key == "contracts":
        cnt, _ = AssetItem.objects.filter(asset_type="contract").delete()
        return cnt
    if module_key == "inventory":
        cnt, _ = AssetItem.objects.filter(asset_type="inventory").delete()
        return cnt
    if module_key == "accounts":
        cnt, _ = AssetItem.objects.filter(asset_type="account").delete()
        return cnt
    if module_key == "assets":
        cnt, _ = AssetItem.objects.all().delete()
        return cnt
    if module_key == "documents":
        cnt, _ = Document.objects.all().delete()
        return cnt
    if module_key == "master_data":
        c1, _ = Category.objects.all().delete()
        c2, _ = Unit.objects.all().delete()
        c3, _ = Status.objects.all().delete()
        c4, _ = Role.objects.all().delete()
        return c1 + c2 + c3 + c4
    return 0


GLOSSARY_PRESET_LABELS = [
    ("general", "Standard (Neutral)"),
    ("kunstverein", "Kunstverein / Kultur & Galerie"),
    ("verein", "Verein / Club (allgemein)"),
    ("business", "Dienstleister / Praxis / Betrieb"),
]

# Base 25 terms: 8 active UI-label mappings + 17 explanatory program-logic terms
_BASE_GLOSSARY_TERMS = [
    # --- A. Active UI-Labels ---
    ("portfolio_title", "Mein Schaufenster", "Schaufenster", "portfolio", 10,
     "Persönlicher Bereich jedes Mitglieds für eigene Einträge mit wählbarer Sichtbarkeit (Entwurf, Intern oder Öffentlich)."),
    ("portfolio_item", "Beitrag", "Beiträge", "portfolio", 20,
     "Ein einzelner Eintrag im persönlichen Schaufenster (Hauptbild + optionale Detailfotos)."),
    ("portfolio_creator", "Mitglied", "Mitglieder", "portfolio", 30,
     "Urheber bzw. Eigentümer eines Eintrags im Schaufenster."),
    ("portfolio_gallery", "Interne Galerie", "Interne Galerien", "portfolio", 40,
     "Gemeinsame Übersicht aller intern freigegebenen Mitglieder-Beiträge."),
    ("offering", "Angebot", "Angebote", "calendar", 10,
     "Wiederverwendbare Beschreibung mit Text, Bild, Preisen und Leitung; daraus werden per Klick konkrete Termine erzeugt."),
    ("program", "Angebotskatalog", "Programme", "calendar", 20,
     "Bündelt mehrere Angebote zu einem Katalog für die öffentliche Webseite und das Druck-PDF."),
    ("instructor", "Leitung", "Leitungen", "calendar", 30,
     "Leitende Person eines Angebots; kann eigene Angebote einreichen und über die Termin-Abrechnung vergütet werden."),
    ("asset", "Ressource / Inventar", "Ressourcen & Inventar", "domain", 10,
     "Gegenstände, Räume, Geräte oder Ausleih-Materialien der Organisation (z. B. Beamer, Raum, Werkzeug)."),
    # --- B. Explanatory Program-Logic Terms ---
    ("stammdaten", "Stammdaten", "Stammdaten", "domain", 20,
     "Zentrale Grundbegriffe (Kategorien, Status, Einheiten, Rollen und dieses Glossar), die in der gesamten App wiederverwendet werden."),
    ("scope", "Geltungsbereich (Scope)", "Geltungsbereiche", "domain", 30,
     "Legt fest, wo eine Kategorie oder ein Status erscheint (z. B. nur bei Personen, nur bei Dokumenten oder überall)."),
    ("rolle_vs_gruppe", "Rolle vs. Benutzergruppe", "Rollen & Gruppen", "domain", 40,
     "Eine Rolle (z. B. Vorstand, Leitung) beschreibt die fachliche Funktion (auch öffentlich sichtbar). Eine Benutzergruppe steuert die Zugriffsrechte beim Login."),
    ("collection", "Liste / Sammlung", "Listen & Sammlungen", "lists", 10,
     "Strukturierter Behälter für zusammengehörige Einträge (z. B. News, Fotoalbum, Sitzungsprotokolle oder Formular-Eingänge)."),
    ("form_inbox", "Formular-Eingang (Inbox)", "Formular-Eingänge", "lists", 20,
     "Automatischer Posteingang für Online-Formulare von der Webseite (z. B. Anmeldungen, Anfragen) mit Status-Workflow (Offen → Bestätigt → Bezahlt)."),
    ("visibility", "Sichtbarkeit (Entwurf / Intern / Öffentlich / Archiv)", "Sichtbarkeiten", "lists", 30,
     "Steuert, wer einen Eintrag sieht: Entwurf (nur selbst), Intern (alle eingeloggten Mitglieder), Öffentlich (auf der Webseite) oder Archiv."),
    ("event_billing", "Termin-Abrechnung & Gutschrift", "Termin-Abrechnungen", "calendar", 40,
     "Übersicht der Teilnehmer, bezahlten Gebühren und Honorar-Abrechnung (inkl. Gutschrift-PDF) pro Kurstermin."),
    ("page_block", "Seitenblock (Baustein)", "Seitenblöcke", "website", 10,
     "Einzelner Abschnitt einer Webseite (z. B. Hero, Text & Bild, Terminliste, Galerie), der frei sortiert und im 12-Spalten-Raster aufgeteilt wird."),
    ("block_anchor", "Sprungmarke / Anker (#...)", "Sprungmarken", "website", 20,
     "Kurzer Name für einen Abschnitt (z. B. kontakt), um direkt dorthin zu verlinken (z. B. /seite/ueber-uns/#kontakt)."),
    ("cockpit", "Redaktions-Cockpit", "Redaktions-Cockpit", "website", 30,
     "Vereinfachte Arbeitsfläche für Redakteure und Presse zum schnellen Pflegen von News, Fotos und Texten."),
    ("print_studio", "Druck-Studio / PDF-Builder", "Druck-Studio", "website", 40,
     "Werkzeug zum Gestalten, Sortieren und Drucken/Exportieren des Programms als Broschüre oder PDF."),
    ("cta_vs_action", "CTA-Button & Aktionslink", "CTA & Aktionslinks", "website", 50,
     "CTA = hervorgehobener Button direkt im Web-Menü (z. B. Kontakt). Aktionslink = zusätzliche dezente Zeile über oder unter dem Menü (z. B. Spenden)."),
    ("mediathek", "Mediathek", "Mediathek", "website", 60,
     "Zentrale Bild- und Medienverwaltung mit automatischer WebP-Optimierung und Urheberrechts-/Lizenznachweis."),
    ("branding", "Organisation & Branding", "Branding", "website", 70,
     "Zentrale Identitätsdaten (Name, Logo, Adresse, Kurztext „Über uns“, Presse-Kontakt) für Webseite, Impressum und PDF-Rückseite."),
    ("ledger", "Kassenbuch (Journal)", "Kassenbuch", "finance", 10,
     "Revisionssichere Erfassung aller Einnahmen und Ausgaben mit Beleg-Upload und Storno-Funktion statt Löschen."),
    ("privacy_gate", "Datenschutz-Einwilligungen", "Datenschutz-Einwilligungen", "general", 10,
     "Persönliche Opt-in-Schalter für öffentliche Sichtbarkeit (Profil, Fotos, Beiträge, Newsletter); jede Änderung wird nach Art. 7 DSGVO protokolliert."),
    ("orphan_cleanup", "Speicher- & Orphan-Bereinigung", "Orphan-Bereinigung", "general", 20,
     "Prüft auf verwaiste Mediendateien (nirgends mehr verlinkt, älter als 24 Std.) und abgelaufene Sitzungen; löscht erst nach Bestätigung."),
]

_PRESET_OVERRIDES = {
    "kunstverein": {
        "portfolio_title": ("Meine Werke", "Meine Werke",
            "Persönlicher Bereich jedes Mitglieds für eigene Kunstwerke mit Sichtbarkeit Entwurf, Nur für Mitglieder (Vereins-Galerie) oder Öffentlich."),
        "portfolio_item": ("Kunstwerk", "Kunstwerke",
            "Jeder Eintrag = ein Kunstwerk (z. B. Hauptansicht + Signatur/Nahaufnahme)."),
        "portfolio_creator": ("Künstler", "Künstler",
            "Künstler bzw. Vereinsmitglied als Urheber eines Werks."),
        "portfolio_gallery": ("Vereins-Galerie", "Vereins-Galerie",
            "Gemeinsame Galerie aller intern für Vereinsmitglieder freigegebenen Kunstwerke."),
        "offering": ("Kursvorlage", "Kursvorlagen",
            "Wiederverwendbare Kursbeschreibung mit Text, Bild, Preisen und Dozent; daraus entstehen konkrete Kurstermine."),
        "program": ("Jahresprogramm", "Programme",
            "Bündelt mehrere Kurse und Workshops zu einem Programm (z. B. Jahresprogramm oder Sommerferienprogramm) für Webseite & Broschüren-PDF."),
        "instructor": ("Dozent", "Dozenten",
            "Kursleitung eines Angebots; kann eigene Kurse einreichen und über die Honorar-Abrechnung vergütet werden."),
        "asset": ("Inventar & Räume (Assets)", "Inventar & Räume",
            "Gegenstände, Räume, Geräte oder Ausleih-Materialien des Vereins (z. B. Beamer, Atelier, Brennofen)."),
        "branding": ("Verein & Branding", "Verein & Branding",
            "Zentrale Vereinsdaten (Name, Logo, Adresse, Kurztext „Über uns“, Presse-Kontakt) für Webseite, Impressum und PDF-Rückseite."),
    },
    "verein": {
        "portfolio_gallery": ("Vereins-Galerie", "Vereins-Galerie",
            "Gemeinsame Übersicht aller intern freigegebenen Vereins-Beiträge."),
        "program": ("Jahresprogramm", "Programme",
            "Bündelt mehrere Vereinsangebote zu einem Jahresprogramm für Webseite und Druck-PDF."),
        "instructor": ("Übungsleiter", "Übungsleiter",
            "Leitende Person eines Vereinsangebots."),
        "branding": ("Verein & Branding", "Verein & Branding",
            "Zentrale Vereinsdaten (Name, Logo, Adresse, Kurztext „Über uns“, Presse-Kontakt)."),
    },
    "business": {
        "portfolio_title": ("Referenzen", "Referenzen",
            "Persönliche oder geschäftliche Referenzprojekte mit wählbarer Sichtbarkeit."),
        "portfolio_item": ("Projekt", "Projekte",
            "Ein einzelnes Referenzprojekt mit Hauptbild und Detailaufnahmen."),
        "portfolio_creator": ("Ansprechpartner", "Ansprechpartner",
            "Zuständige Person für ein Referenzprojekt."),
        "offering": ("Leistung", "Leistungen",
            "Wiederverwendbare Leistungsbeschreibung mit Konditionen und Zuständigkeit."),
        "instructor": ("Berater / Leitung", "Berater",
            "Zuständige Fachkraft für eine Leistung oder einen Termin."),
    },
}


_DEFAULT_GLOSSARY_AUDIENCES = {
    "asset": "role",
    "collection": "role",
    "form_inbox": "role",
    "event_billing": "role",
    "page_block": "role",
    "block_anchor": "role",
    "cockpit": "role",
    "print_studio": "role",
    "cta_vs_action": "role",
    "mediathek": "role",
    "branding": "role",
    "ledger": "role",
    "stammdaten": "admin",
    "scope": "admin",
    "rolle_vs_gruppe": "admin",
    "orphan_cleanup": "admin",
}


def get_glossary_map() -> dict:
    """Return cached dict {key: {label, plural_label, description, scope, help_audience, show_in_help}}."""
    from .models import GlossaryTerm
    try:
        from django.core.cache import cache
        cached = cache.get(GlossaryTerm._CACHE_KEY)
        if cached is not None:
            return cached
    except Exception:
        cache = None

    data = {}
    try:
        for row in GlossaryTerm.objects.all().values(
            "key", "label", "plural_label", "description", "scope", "help_audience", "show_in_help", "position"
        ):
            data[row["key"]] = {
                "label": row["label"],
                "plural_label": row["plural_label"] or row["label"],
                "description": row["description"],
                "scope": row["scope"],
                "help_audience": row.get("help_audience") or "all",
                "show_in_help": bool(row["show_in_help"]),
                "position": row["position"],
            }
    except Exception:
        return {}

    if cache is not None:
        try:
            cache.set(GlossaryTerm._CACHE_KEY, data, 60)
        except Exception:
            pass
    return data


def get_term(key: str, default: str = "", plural: bool = False) -> str:
    entry = get_glossary_map().get(key)
    if not entry:
        return default
    if plural:
        return entry.get("plural_label") or entry.get("label") or default
    return entry.get("label") or default


def get_term_description(key: str, default: str = "") -> str:
    entry = get_glossary_map().get(key)
    if not entry:
        return default
    return entry.get("description") or default


def get_help_glossary_items(
    user=None,
    allowed_scopes: set[str] | None = None,
    is_admin: bool | None = None,
) -> list[dict]:
    """Return glossary terms marked for Help Center, optionally filtered by user role & allowed scopes."""
    from .models import GLOSSARY_AUDIENCE_CHOICES, GLOSSARY_SCOPE_CHOICES, GlossaryTerm

    scope_labels = dict(GLOSSARY_SCOPE_CHOICES)
    audience_labels = dict(GLOSSARY_AUDIENCE_CHOICES)
    admin_flag = False
    resolved_scopes: set[str] | None = None

    if user is not None:
        admin_flag = (
            bool(is_admin)
            if is_admin is not None
            else bool(getattr(user, "is_superuser", False) or getattr(user, "is_staff", False))
        )
        if allowed_scopes is not None:
            resolved_scopes = set(allowed_scopes)
        elif admin_flag:
            resolved_scopes = {k for k, _ in GLOSSARY_SCOPE_CHOICES}
        else:
            resolved_scopes = set()
            try:
                if any(get_module_access(user, m) != "none" for m in ("persons", "assets", "documents")):
                    resolved_scopes.add("domain")
            except Exception:
                pass

    items = []
    try:
        for t in GlossaryTerm.objects.filter(show_in_help=True).order_by("scope", "position", "label"):
            aud = getattr(t, "help_audience", "all") or "all"
            if user is not None:
                if aud == "admin" and not admin_flag:
                    continue
                if aud == "role" and not admin_flag:
                    if not resolved_scopes or t.scope not in resolved_scopes:
                        continue
            items.append({
                "key": t.key,
                "label": t.label,
                "plural_label": t.plural_label,
                "description": t.description,
                "scope": t.scope,
                "scope_label": scope_labels.get(t.scope, t.scope),
                "help_audience": aud,
                "help_audience_label": audience_labels.get(aud, aud),
            })
    except Exception:
        pass
    return items


def apply_glossary_preset(profile: str = "general", overwrite: bool = True) -> int:
    """Seed or update GlossaryTerm entries for a preset profile ('general', 'kunstverein', 'verein', 'business')."""
    from .models import GlossaryTerm

    prof = (profile or "general").strip().lower()
    overrides = _PRESET_OVERRIDES.get(prof, {})
    count = 0
    for key, label, plural_label, scope, pos, desc in _BASE_GLOSSARY_TERMS:
        if key in overrides:
            label, plural_label, desc = overrides[key]
        aud = _DEFAULT_GLOSSARY_AUDIENCES.get(key, "all")
        if overwrite:
            GlossaryTerm.objects.update_or_create(
                key=key,
                defaults={
                    "label": label,
                    "plural_label": plural_label,
                    "description": desc,
                    "scope": scope,
                    "help_audience": aud,
                    "position": pos,
                    "show_in_help": True,
                },
            )
            count += 1
        else:
            _, created = GlossaryTerm.objects.get_or_create(
                key=key,
                defaults={
                    "label": label,
                    "plural_label": plural_label,
                    "description": desc,
                    "scope": scope,
                    "help_audience": aud,
                    "position": pos,
                    "show_in_help": True,
                },
            )
            if created:
                count += 1
    GlossaryTerm.invalidate_cache()
    return count
