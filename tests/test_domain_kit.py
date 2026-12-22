import os
import sys

import django
from django.conf import settings
from django.core.management import call_command
from django.test import Client, TestCase

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DS_DIR = os.path.join(os.path.dirname(BASE_DIR), "django-design-studio")
for p in (BASE_DIR, DS_DIR):
    if p not in sys.path and os.path.isdir(p):
        sys.path.insert(0, p)

if not settings.configured:
    settings.configure(
        DEBUG=True,
        SECRET_KEY="test-domain-kit",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=[
            "django.contrib.auth",
            "django.contrib.contenttypes",
            "django.contrib.sessions",
            "django.contrib.messages",
            "django.contrib.staticfiles",
            "design_studio",
            "domain_kit",
        ],
        MIDDLEWARE=[
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.middleware.common.CommonMiddleware",
            "django.middleware.csrf.CsrfViewMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
            "django.contrib.messages.middleware.MessageMiddleware",
        ],
        ROOT_URLCONF="tests.test_domain_kit",
        TEMPLATES=[{
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "APP_DIRS": True,
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                    "django.contrib.messages.context_processors.messages",
                    "design_studio.context_processors.theme_context",
                    "domain_kit.context_processors.domain_context",
                ],
            },
        }],
        STATIC_URL="/static/",
    )
    django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import include, path
from domain_kit.models import AssetItem, Category, Document, DomainModuleSettings, Person, Status, Unit
from domain_kit.services import get_module_access, purge_module_data, seed_domain_defaults

User = get_user_model()

urlpatterns = [
    path("design-studio/", include("design_studio.urls")),
    path("domain/", include("domain_kit.urls")),
]


class DomainKitTests(TestCase):
    def setUp(self):
        seed_domain_defaults()
        DomainModuleSettings.get_solo().apply_profile("all")
        self.admin = User.objects.create_user(username="hr_admin", password="pw", is_staff=True)
        self.guest = User.objects.create_user(username="guest_u", password="pw")
        self.guest.groups.add(Group.objects.get(name="Gast"))
        self.emp = User.objects.create_user(username="emp_u", password="pw")
        self.emp.groups.add(Group.objects.get(name="Mitarbeiter"))
        self.client = Client()

    def test_master_data_status_position_ordering_and_purpose_filtering(self):
        statuses = list(Status.objects.values_list("name", flat=True))
        # Must follow position (Offen=10, Begonnen=20, ..., Zu klein=90, Archiviert=100), not alphabetical
        self.assertEqual(statuses[0], "Offen")
        self.assertEqual(statuses[1], "Begonnen")
        self.assertIn("Zu groß", statuses)
        self.assertIn("Zu klein", statuses)

        person_cats = list(Category.for_purpose("person").values_list("name", flat=True))
        self.assertIn("Mitarbeiter", person_cats)
        self.assertIn("Gast", person_cats)
        self.assertIn("Personalverantwortlicher", person_cats)
        self.assertNotIn("Girokonto", person_cats)

        symbols = list(Unit.objects.values_list("symbol", flat=True))
        for sym in ("Stk.", "€", "m", "Std.", "l", "m²"):
            self.assertIn(sym, symbols)

    def test_group_permission_matrix_and_module_toggle_and_purge(self):
        self.assertEqual(get_module_access(self.guest, "persons"), "read")
        self.assertEqual(get_module_access(self.guest, "accounts"), "none")
        self.assertEqual(get_module_access(self.emp, "inventory"), "write")
        self.assertEqual(get_module_access(self.emp, "persons"), "read")

        # Guest cannot POST to persons
        self.client.force_login(self.guest)
        forbidden = self.client.post("/domain/persons/", {"action": "create_person", "first_name": "Nope"})
        self.assertEqual(forbidden.status_code, 403)

        # Guest with assets=read, inventory=read, contracts=none, accounts=none
        AssetItem.objects.create(asset_type="account", title="Geheimes Konto", quantity="9999.00")
        AssetItem.objects.create(asset_type="inventory", title="Öffentlicher Drucker", quantity="200.00")
        ov_html = self.client.get("/domain/assets/?tab=overview").content.decode("utf-8")
        self.assertIn("Öffentlicher Drucker", ov_html)
        self.assertNotIn("Geheimes Konto", ov_html)
        self.assertEqual(self.client.get("/domain/assets/?tab=account").status_code, 403)

        # Disable persons globally
        solo = DomainModuleSettings.get_solo()
        solo.enable_persons = False
        solo.save()
        self.assertEqual(get_module_access(self.admin, "persons"), "none")

    def test_persons_assets_documents_and_global_search_pages(self):
        self.client.force_login(self.admin)

        # 1. Create Person + Address
        self.client.post(
            "/domain/persons/",
            {"action": "create_person", "first_name": "Max", "last_name": "Muster", "company": "NAS GmbH"},
        )
        p = Person.objects.get(first_name="Max")
        self.client.post(
            "/domain/persons/",
            {"action": "create_address", "person_id": p.id, "label": "Büro", "street": "Hauptstr. 1", "city": "Berlin"},
        )
        persons_resp = self.client.get("/domain/persons/?tab=persons")
        self.assertEqual(persons_resp.status_code, 200)
        persons_html = persons_resp.content.decode("utf-8")
        self.assertIn(f'id="personEditModal-{p.id}"', persons_html)
        self.assertNotIn('id=""', persons_html)
        self.assertEqual(self.client.get("/domain/persons/?tab=addresses").status_code, 200)

        # 2. Create Contract, Inventory, Account & Document
        eur = Unit.objects.get(symbol="€")
        for atype, title, val in (
            ("contract", "Glasfaser Vertrag", "59.90"),
            ("inventory", "Synology NAS DS923+", "650.00"),
            ("account", "Geschäftskonto", "12500.00"),
        ):
            self.client.post(
                "/domain/assets/",
                {
                    "action": "create_asset",
                    "asset_type": atype,
                    "title": title,
                    "quantity": val,
                    "unit_id": eur.id,
                    "person_id": p.id,
                },
            )
        self.assertEqual(AssetItem.objects.count(), 3)
        self.assertEqual(self.client.get("/domain/assets/?tab=overview").status_code, 200)
        self.assertEqual(self.client.get("/domain/assets/?tab=contract").status_code, 200)
        self.assertEqual(self.client.get("/domain/assets/?tab=inventory").status_code, 200)
        self.assertEqual(self.client.get("/domain/assets/?tab=account").status_code, 200)

        # 3. Document & Global Search
        self.client.post(
            "/domain/documents/",
            {"action": "create_doc", "title": "Rechnung Synology", "topic": "inventory", "amount": "650.00", "unit_id": eur.id},
        )
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(self.client.get("/domain/documents/").status_code, 200)

        search_resp = self.client.get("/domain/search/?q=Synology")
        self.assertEqual(search_resp.status_code, 200)
        html = search_resp.content.decode("utf-8")
        self.assertIn("Synology NAS DS923+", html)
        self.assertIn("Rechnung Synology", html)

        # 4. Purge inventory
        purge_module_data("inventory")
        self.assertEqual(AssetItem.objects.filter(asset_type="inventory").count(), 0)
        self.assertEqual(AssetItem.objects.filter(asset_type="contract").count(), 1)

    def test_initial_django_groups_custom_group_and_color_picker(self):
        from domain_kit.models import Role

        for gname in ("Gast", "Mitarbeiter", "Personalverantwortlicher"):
            self.assertTrue(Group.objects.filter(name=gname).exists())

        self.client.force_login(self.admin)
        self.client.post("/domain/settings/", {"action": "create_group", "group_name": "Buchhaltung"})
        self.assertTrue(Group.objects.filter(name="Buchhaltung").exists())

        settings_html = self.client.get("/domain/settings/?tab=modules").content.decode("utf-8")
        self.assertIn("Gruppe: Buchhaltung", settings_html)
        self.assertIn("ds-tabs", settings_html)
        self.assertIn("ds-tab-panel", settings_html)

        self.client.post(
            "/domain/settings/",
            {
                "action": "create_category",
                "name": "Sonderkategorie",
                "purpose": "general",
                "color_state": "3",
                "use_custom_color": "on",
                "custom_color": "#FF5500",
            },
        )
        cat = Category.objects.get(name="Sonderkategorie")
        self.assertEqual(cat.custom_color, "#FF5500")
        self.assertEqual(cat.badge_style, "background: #FF5500;")

        self.client.post(
            "/domain/settings/",
            {"action": "create_role", "name": "Projektleiter", "color_state": "8"},
        )
        role = Role.objects.get(name="Projektleiter")
        self.assertEqual(role.badge_style, "background: var(--theme-state-8, var(--app-primary));")

        # Non-superuser staff cannot purge; superuser needs explicit confirmation
        forbidden_purge = self.client.post("/domain/settings/", {"action": "purge_module", "module_key": "categories"})
        self.assertEqual(forbidden_purge.status_code, 403)
        super_u = User.objects.create_superuser(username="root_adm", password="pw", email="r@example.com")
        self.client.force_login(super_u)
        self.client.post("/domain/settings/", {"action": "purge_module", "module_key": "master_data"})
        self.assertTrue(Category.objects.filter(name="Sonderkategorie").exists())
        self.client.post(
            "/domain/settings/",
            {"action": "purge_module", "module_key": "master_data", "confirm_purge": "master_data"},
        )
        self.assertFalse(Category.objects.filter(name="Sonderkategorie").exists())

    def test_document_real_file_upload_ajax_and_download(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        with tempfile.TemporaryDirectory() as media_tmp:
            with self.settings(MEDIA_ROOT=media_tmp):
                self.client.force_login(self.admin)
                f = SimpleUploadedFile("vertrag.pdf", b"%PDF-1.4 test content", content_type="application/pdf")
                resp = self.client.post(
                    "/domain/documents/",
                    {"action": "create_doc", "title": "", "topic": "contract", "file": f},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["title"], "vertrag.pdf")
                self.assertEqual(data["file_name"], "vertrag.pdf")

                dl = self.client.get(f"/domain/documents/{data['id']}/download/")
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(b"".join(dl.streaming_content), b"%PDF-1.4 test content")

    def test_docx_and_txt_fulltext_extraction_and_global_search(self):
        import io
        import tempfile
        import zipfile
        from django.core.files.uploadedfile import SimpleUploadedFile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>GeheimerWartungsCode99</w:t></w:r></w:p></w:body></w:document>',
            )

        with tempfile.TemporaryDirectory() as media_tmp:
            with self.settings(MEDIA_ROOT=media_tmp):
                self.client.force_login(self.admin)
                docx_file = SimpleUploadedFile("protokoll.docx", buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                resp = self.client.post(
                    "/domain/documents/",
                    {"action": "create_doc", "title": "Wartungsprotokoll", "topic": "general", "file": docx_file},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp.status_code, 200)
                doc = Document.objects.get(pk=resp.json()["id"])
                self.assertIn("GeheimerWartungsCode99", doc.extracted_text)

                search_html = self.client.get("/domain/search/?q=GeheimerWartungsCode99").content.decode("utf-8")
                self.assertIn("Wartungsprotokoll", search_html)

    def test_multi_upload_inline_view_person_photo_and_address_edit(self):
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from domain_kit.models import Address
        self.client.force_login(self.admin)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            with self.settings(MEDIA_ROOT=tmpdir):
                f1 = SimpleUploadedFile("eins.txt", b"Erste Datei", content_type="text/plain")
                f2 = SimpleUploadedFile("zwei.txt", b"Zweite Datei", content_type="text/plain")
                resp = self.client.post(
                    "/domain/documents/",
                    {"action": "create_doc", "topic": "general", "file": [f1, f2]},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["count"], 2)
                doc_id = resp.json()["ids"][0]
                view_resp = self.client.get(f"/domain/documents/{doc_id}/view/")
                self.assertEqual(view_resp.status_code, 200)
                self.assertIn("inline", view_resp.get("Content-Disposition", ""))
                self.assertEqual(view_resp.get("X-Frame-Options"), "SAMEORIGIN")
                view_resp.close()

                csv_file = SimpleUploadedFile("tabelle.csv", b"Name;Wert\nTest;42\n", content_type="text/csv")
                r_csv = self.client.post(
                    "/domain/documents/",
                    {"action": "create_doc", "topic": "general", "file": csv_file},
                    HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                )
                prev_resp = self.client.get(f"/domain/documents/{r_csv.json()['id']}/preview/")
                self.assertEqual(prev_resp.status_code, 200)
                self.assertIn("<table", prev_resp.json()["html"])
                self.assertIn("42", prev_resp.json()["html"])

                photo = SimpleUploadedFile("avatar.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
                self.client.post(
                    "/domain/persons/",
                    {
                        "action": "create_person",
                        "salutation": "Frau",
                        "title_prefix": "Dr.",
                        "first_name": "Erika",
                        "last_name": "Muster",
                        "job_title": "Leitung",
                        "photo": photo,
                    },
                )
                p = Person.objects.get(first_name="Erika")
                self.assertEqual(p.title_prefix, "Dr.")
                photo_resp = self.client.get(f"/domain/persons/{p.id}/photo/")
                self.assertEqual(photo_resp.status_code, 200)
                photo_resp.close()

                self.client.post(
                    "/domain/persons/",
                    {
                        "action": "create_address",
                        "person_id": str(p.id),
                        "label": "Büro",
                        "street": "Hauptstr. 1",
                        "city": "Berlin",
                    },
                )
                addr = Address.objects.get(person=p)
                self.client.post(
                    "/domain/persons/",
                    {
                        "action": "update_address",
                        "pk": str(addr.id),
                        "person_id": str(p.id),
                        "label": "Büro",
                        "street": "Hauptstr. 1",
                        "address_addition": "2. OG",
                        "city": "Berlin",
                        "state": "Berlin",
                        "phone": "030-1234",
                    },
                )
                addr.refresh_from_db()
                self.assertEqual(addr.address_addition, "2. OG")
                self.assertEqual(addr.phone, "030-1234")

    def test_modular_profiles_and_view_redirects(self):
        self.client.force_login(self.admin)
        solo = DomainModuleSettings.get_solo()

        # Apply profile 'documents'
        solo.apply_profile("documents")
        self.assertTrue(solo.enable_documents)
        self.assertTrue(solo.enable_global_search)
        self.assertFalse(solo.enable_persons)
        self.assertFalse(solo.enable_assets)

        # Accessing disabled persons view redirects
        resp = self.client.get("/domain/persons/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/domain/settings/", resp.headers.get("Location", ""))

        # Apply profile via POST in settings view
        post_resp = self.client.post("/domain/settings/", {"action": "save_modules", "apply_profile": "persons"})
        self.assertEqual(post_resp.status_code, 302)
        solo.refresh_from_db()
        self.assertTrue(solo.enable_persons)
        self.assertFalse(solo.enable_assets)
        self.assertFalse(solo.enable_documents)

        # Persons is now accessible (200), assets redirects (302)
        self.assertEqual(self.client.get("/domain/persons/").status_code, 200)
        self.assertEqual(self.client.get("/domain/assets/").status_code, 302)


    def test_global_search_renders_master_data_addresses_custom_provider_and_scope_filter(self):
        from domain_kit.models import Address
        from domain_kit.search_engine import _extract_snippet

        self.client.force_login(self.admin)
        p = Person.objects.create(first_name="Clara", last_name="Test")
        Address.objects.create(person=p, label="Privat", street="Lindenallee 42", postal_code="70173", city="Stuttgart")

        # 1. Master data category & address MUST render in HTML (previously dropped!)
        r_cat = self.client.get("/domain/search/?q=Mitarbeiter")
        self.assertEqual(r_cat.status_code, 200)
        html_cat = r_cat.content.decode("utf-8")
        self.assertIn("Stammdaten", html_cat)
        self.assertIn("Mitarbeiter", html_cat)

        r_addr = self.client.get("/domain/search/?q=Lindenallee")
        self.assertEqual(r_addr.status_code, 200)
        self.assertIn("Lindenallee 42", r_addr.content.decode("utf-8"))

        # 2. Custom provider via DOMAIN_SEARCH_PROVIDERS & scope filter
        def fake_app_provider(req, q):
            hits = []
            if q and "hafer" in q.lower():
                hits.append({
                    "title": "Haferflocken mit Beeren",
                    "subtitle": "380 kcal",
                    "snippet": "Frühstück-Vorlage",
                    "badge": "Mahlzeit",
                    "url": "/meals/",
                    "url_label": "Zu Mahlzeiten",
                })
            return [{"key": "app_meals", "label": "Mahlzeiten", "icon": "bi-egg-fried", "hits": hits}]

        from unittest.mock import patch
        with self.settings(DOMAIN_SEARCH_PROVIDERS=["tests.test_domain_kit.fake_provider"]), \
             patch("domain_kit.search_engine.import_string", return_value=fake_app_provider):
            r_prov = self.client.get("/domain/search/?q=Hafer&scope=app_meals")
            self.assertEqual(r_prov.status_code, 200)
            body = r_prov.content.decode("utf-8")
            self.assertIn("Haferflocken mit Beeren", body)
            self.assertIn("Mahlzeiten", body)

        # 3. Authenticated user in unrelated group (not explicitly blocked) can still access Global Search
        other_grp = Group.objects.create(name="Benutzer")
        plain_user = User.objects.create_user(username="plain_u", password="pw")
        plain_user.groups.add(other_grp)
        self.client.force_login(plain_user)
        r_plain = self.client.get("/domain/search/?q=Test")
        self.assertEqual(r_plain.status_code, 200)

        self.assertIn("Treffer", _extract_snippet("Das ist ein langer Treffer Text zum Prüfen", "Treffer"))

    def test_member_self_service_editorial_and_auto_group_rows(self):
        from domain_kit.models import Address, DomainGroupPermission, Person
        from domain_kit.services import ensure_group_permission_rows, has_editorial_access

        # 1. Seeded groups include Redakteur, Mitglied / Portal, Buchhaltung / Kassierer, Leitung / Vorstand
        red_grp = Group.objects.get(name="Redakteur")
        mem_grp = Group.objects.get(name="Mitglied / Portal")
        self.assertEqual(DomainGroupPermission.objects.get(group=red_grp, module_key="documents").access_level, "write")
        self.assertEqual(DomainGroupPermission.objects.get(group=red_grp, module_key="master_data").access_level, "none")
        self.assertEqual(DomainGroupPermission.objects.get(group=mem_grp, module_key="persons").access_level, "none")

        # 2. Manual group gets 'none' initialized automatically
        custom_grp = Group.objects.create(name="Testgruppe")
        ensure_group_permission_rows()
        self.assertEqual(DomainGroupPermission.objects.get(group=custom_grp, module_key="persons").access_level, "none")

        # 3. Redakteur has editorial access without is_staff
        red_user = User.objects.create_user(username="redakteur_u", password="pw", is_staff=False)
        red_user.groups.add(red_grp)
        self.assertTrue(has_editorial_access(red_user))

        # 4. Member self-service (/domain/me/)
        mem_user = User.objects.create_user(username="mitglied_u", password="pw", is_staff=False)
        mem_user.groups.add(mem_grp)
        other_person = Person.objects.create(first_name="Fremd", last_name="Person")
        other_addr = Address.objects.create(person=other_person, label="Fremd", street="Fremdstr. 1", city="Berlin")
        own_person = Person.objects.create(first_name="Max", last_name="Mitglied", user=mem_user, email="alt@example.com")

        self.client.force_login(mem_user)
        self.assertEqual(self.client.get("/domain/persons/").status_code, 403)
        r_me = self.client.get("/domain/me/")
        self.assertEqual(r_me.status_code, 200)
        self.assertContains(r_me, "Max Mitglied")

        self.client.post("/domain/me/", {"action": "save_contact", "email": "neu@example.com", "phone": "01234", "mobile": "0170"})
        own_person.refresh_from_db()
        self.assertEqual(own_person.email, "neu@example.com")
        self.assertEqual(own_person.phone, "01234")

        self.client.post("/domain/me/", {"action": "create_address", "label": "Privat", "street": "Hauptstr. 5", "postal_code": "12345", "city": "Ulm", "country": "Deutschland"})
        self.assertTrue(own_person.addresses.filter(street="Hauptstr. 5").exists())

        # Cannot delete another person's address
        self.client.post("/domain/me/", {"action": "delete_address", "pk": other_addr.id})
        self.assertTrue(Address.objects.filter(pk=other_addr.id).exists())

    def test_no_missing_migrations(self):
        call_command("makemigrations", "domain_kit", "--check", "--dry-run", verbosity=0)

    def test_document_edit_valid_until_and_status_scope(self):
        from datetime import timedelta
        from django.utils import timezone
        from domain_kit.models import Category, Document, DomainModuleSettings, Status

        solo = DomainModuleSettings.get_solo()
        solo.enable_documents = True
        solo.save()
        self.client.force_login(self.admin)

        st = Status.objects.create(name="Geprüft", scope="document", position=15)
        cat = Category.objects.create(name="Bescheid", purpose="document")
        soon = (timezone.localdate() + timedelta(days=10)).isoformat()

        r_create = self.client.post("/domain/documents/", {
            "action": "create_doc",
            "title": "Zuwendungsbescheid",
            "topic": "general",
            "category_id": str(cat.id),
            "status_id": str(st.id),
            "valid_until": soon,
            "tags": "2026, wichtig",
            "notes": "Erstnotiz",
        })
        self.assertEqual(r_create.status_code, 302)
        doc = Document.objects.get(title="Zuwendungsbescheid")
        self.assertEqual(doc.category_id, cat.id)
        self.assertEqual(doc.status_id, st.id)
        self.assertTrue(doc.expires_soon)
        self.assertFalse(doc.is_expired)

        r_get = self.client.get("/domain/documents/")
        self.assertContains(r_get, "Läuft bald ab")
        self.assertContains(r_get, f'id="docEditModal-{doc.id}"')
        self.assertContains(r_get, cat.badge_style)

        r_flt = self.client.get(f"/domain/documents/?category={cat.id}&status={st.id}")
        self.assertContains(r_flt, "Zuwendungsbescheid")
        r_flt_empty = self.client.get("/domain/documents/?category=999999")
        self.assertNotContains(r_flt_empty, "Zuwendungsbescheid")

        r_st = self.client.get("/domain/settings/?tab=statuses&scope=document")
        self.assertContains(r_st, "Geprüft")

        r_edit = self.client.post("/domain/documents/", {
            "action": "update_doc",
            "pk": str(doc.id),
            "title": "Zuwendungsbescheid Neu",
            "topic": "contract",
            "category_id": str(cat.id),
            "status_id": str(st.id),
            "valid_until": (timezone.localdate() - timedelta(days=1)).isoformat(),
            "notes": "Aktualisiert",
        })
        self.assertEqual(r_edit.status_code, 302)
        doc.refresh_from_db()
        self.assertEqual(doc.title, "Zuwendungsbescheid Neu")
        self.assertEqual(doc.topic, "contract")
        self.assertTrue(doc.is_expired)

    def test_asset_modal_single_category_and_scope_attributes(self):
        self.client.force_login(self.admin)
        Category.objects.create(name="AllgemeinAssetCat", purpose="asset")
        Status.objects.create(name="Lagernd", scope="inventory")
        resp = self.client.get("/domain/assets/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertEqual(html.count('id="assetCreateCategory"'), 1)
        create_cat_block = html.split('id="assetCreateCategory"', 1)[1].split("</select>", 1)[0]
        self.assertEqual(create_cat_block.count("AllgemeinAssetCat"), 1)
        self.assertIn('data-purpose="asset"', create_cat_block)
        self.assertIn('data-scope="inventory"', html)

    def test_person_modal_uses_person_purpose_and_scope_only(self):
        self.client.force_login(self.admin)
        Category.objects.create(name="MitgliedCat", purpose="person")
        Category.objects.create(name="VertragOnlyCat", purpose="contract")
        Status.objects.create(name="AktivPerson", scope="person")
        Status.objects.create(name="NurDokumentStatus", scope="document")
        resp = self.client.get("/domain/persons/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        person_modal = html.split('id="personCreateModal"', 1)[1].split("</form>", 1)[0]
        self.assertIn("MitgliedCat", person_modal)
        self.assertNotIn("VertragOnlyCat", person_modal)
        self.assertIn("AktivPerson", person_modal)
        self.assertNotIn("NurDokumentStatus", person_modal)

    def test_role_settings_shows_and_saves_person_categories(self):
        from domain_kit.models import Role

        self.client.force_login(self.admin)
        cat_p = Category.objects.create(name="RollenPersonCat", purpose="person")
        Category.objects.create(name="RollenVertragCat", purpose="contract")
        resp = self.client.get("/domain/settings/?tab=roles")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "RollenPersonCat")
        self.assertNotContains(resp, "RollenVertragCat")

        r_create = self.client.post("/domain/settings/?tab=roles", {
            "action": "create_role",
            "name": "Kurator",
            "category_id": str(cat_p.id),
            "position": "5",
        })
        self.assertEqual(r_create.status_code, 302)
        role = Role.objects.get(name="Kurator")
        self.assertEqual(role.category_id, cat_p.id)

    def test_stammdaten_units_edit_and_status_scope_labels(self):
        from domain_kit.models import Unit

        self.client.force_login(self.admin)
        r_u = self.client.post("/domain/settings/?tab=units", {
            "action": "create_unit",
            "name": "TestEinheit",
            "symbol": "te",
            "dimension": "weight",
            "decimals": "3",
            "position": "5",
        })
        self.assertEqual(r_u.status_code, 302)
        unit = Unit.objects.get(name="TestEinheit")
        self.assertEqual(unit.dimension, "weight")
        self.assertEqual(unit.decimals, 3)

        r_u_upd = self.client.post("/domain/settings/?tab=units", {
            "action": "update_unit",
            "pk": str(unit.id),
            "name": "TestEinheit Neu",
            "symbol": "te",
            "dimension": "weight",
            "decimals": "1",
            "position": "2",
        })
        self.assertEqual(r_u_upd.status_code, 302)
        unit.refresh_from_db()
        self.assertEqual(unit.name, "TestEinheit Neu")
        self.assertEqual(unit.decimals, 1)

        r_st = self.client.post("/domain/settings/?tab=statuses", {
            "action": "create_status",
            "name": "Abgeschlossen",
            "scope": "person",
            "is_final": "on",
            "position": "",
            "return_scope": "person",
        })
        self.assertEqual(r_st.status_code, 302)
        self.assertIn("scope=person", r_st["Location"])
        st_page = self.client.get("/domain/settings/?tab=statuses&scope=person")
        self.assertContains(st_page, "Personen &amp; Adressen")
        self.assertTrue(Status.objects.get(name="Abgeschlossen").is_final)

    def test_person_create_login_password_and_groups_without_admin(self):
        self.client.force_login(self.admin)
        grp_schrift, _ = Group.objects.get_or_create(name="Schriftführer")
        grp_mitgl, _ = Group.objects.get_or_create(name="Mitglied / Portal")
        r = self.client.post("/domain/persons/", {
            "action": "create_person",
            "first_name": "Sabine",
            "last_name": "Schreiber",
            "email": "sabine@example.org",
            "create_login": "1",
            "new_password": "StartPw123!",
            "auth_group_ids_present": "1",
            "auth_group_ids": [str(grp_schrift.id)],
        })
        self.assertEqual(r.status_code, 302)
        p = Person.objects.get(first_name="Sabine", last_name="Schreiber")
        self.assertIsNotNone(p.user)
        self.assertEqual(p.user.username, "sabine.schreiber")
        self.assertFalse(p.user.is_staff)
        self.assertTrue(p.user.check_password("StartPw123!"))
        self.assertTrue(p.user.groups.filter(pk=grp_schrift.id).exists())

        r_upd = self.client.post("/domain/persons/", {
            "action": "update_person",
            "pk": str(p.id),
            "first_name": "Sabine",
            "last_name": "Schreiber",
            "user_id": str(p.user.id),
            "new_password": "NewPw456!",
            "user_active_present": "1",
            "auth_group_ids_present": "1",
            "auth_group_ids": [str(grp_mitgl.id)],
        })
        self.assertEqual(r_upd.status_code, 302)
        p.user.refresh_from_db()
        self.assertFalse(p.user.is_active)
        self.assertTrue(p.user.check_password("NewPw456!"))
        self.assertFalse(p.user.groups.filter(pk=grp_schrift.id).exists())
        self.assertTrue(p.user.groups.filter(pk=grp_mitgl.id).exists())

    def test_user_id_link_requires_can_logins_and_blocks_superuser_escalation(self):
        from django.contrib.auth.models import Group
        from domain_kit.models import DomainGroupPermission, Person
        User = get_user_model()
        su = User.objects.create_superuser(username="su_target", email="su@example.com", password="pw")
        grp_hr, _ = Group.objects.get_or_create(name="Schriftführer")
        DomainGroupPermission.objects.update_or_create(
            group=grp_hr,
            module_key="persons",
            defaults={"access_level": "write"},
        )
        writer = User.objects.create_user(username="writer_only", password="pw", is_staff=False)
        writer.groups.add(grp_hr)
        target_p = Person.objects.create(first_name="Target", last_name="Person")

        self.client.force_login(writer)
        self.client.post("/domain/persons/", {
            "action": "update_person",
            "pk": str(target_p.id),
            "first_name": "Target",
            "last_name": "Person",
            "user_id": str(su.id),
        })
        target_p.refresh_from_db()
        self.assertIsNone(target_p.user)

        grp_board, _ = Group.objects.get_or_create(name="Leitung / Vorstand")
        DomainGroupPermission.objects.update_or_create(
            group=grp_board,
            module_key="persons",
            defaults={"access_level": "write"},
        )
        board = User.objects.create_user(username="board_mgr", password="pw", is_staff=False)
        board.groups.add(grp_board)
        self.client.force_login(board)
        self.client.post("/domain/persons/", {
            "action": "update_person",
            "pk": str(target_p.id),
            "first_name": "Target",
            "last_name": "Person",
            "user_id": str(su.id),
        })
        target_p.refresh_from_db()
        self.assertIsNone(target_p.user)

    def test_categories_search_and_design_studio_state_labels(self):
        Category.objects.create(name="Werkzeug", code="WZ", purpose="inventory", color_state=1)
        Category.objects.create(name="Mitgliedsbeitrag", code="MB", purpose="account", color_state=7)
        self.client.force_login(self.admin)
        r = self.client.get("/domain/settings/?tab=categories&q=Werk")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Werkzeug")
        self.assertNotContains(r, "Mitgliedsbeitrag")
        self.assertContains(r, "OK / Ampel Grün (Success)")
        r_all = self.client.get("/domain/settings/?tab=categories")
        self.assertContains(r_all, "Neutral / Inaktiv (Secondary)")

    def test_schriftfuehrer_sees_general_docs_but_not_person_dsgvo_docs(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group
        from domain_kit.models import DomainGroupPermission

        User = get_user_model()

        g_schrift, _ = Group.objects.get_or_create(name="Schriftführer")
        DomainGroupPermission.objects.update_or_create(group=g_schrift, module_key="documents", defaults={"access_level": "read"})
        DomainGroupPermission.objects.update_or_create(group=g_schrift, module_key="persons", defaults={"access_level": "read"})

        u_schrift = User.objects.create_user(username="schrift_dom", password="pw")
        u_schrift.groups.add(g_schrift)

        p = Person.objects.create(first_name="Clara", last_name="Dozent")
        doc_general = Document.objects.create(title="Vereinssatzung", topic="general")
        doc_person = Document.objects.create(title="Dozentenvertrag Clara", topic="person", person=p)

        self.client.force_login(u_schrift)
        r_docs = self.client.get("/domain/documents/")
        self.assertEqual(r_docs.status_code, 200)
        self.assertContains(r_docs, "Vereinssatzung")
        self.assertNotContains(r_docs, "Dozentenvertrag Clara")

        r_pers = self.client.get("/domain/persons/")
        self.assertEqual(r_pers.status_code, 200)
        self.assertNotContains(r_pers, "Dozentenvertrag Clara")
        self.assertEqual(self.client.get(f"/domain/documents/{doc_person.id}/preview/").status_code, 403)
        self.assertEqual(self.client.get(f"/domain/documents/{doc_general.id}/preview/").status_code, 200)

    def test_crm_redesign_org_type_filters_drawer_vcard_and_sensitive_docs(self):
        from domain_kit.models import Address, DomainGroupPermission

        self.client.force_login(self.admin)
        # 1. Create organization without first_name
        res_create = self.client.post("/domain/persons/", {
            "action": "create_person",
            "contact_type": "organization",
            "company": "Muster Druckerei GmbH",
            "email": "info@muster-druck.de",
            "phone": "07191-12345",
            "is_public": "1",
        })
        self.assertEqual(res_create.status_code, 302)
        org = Person.objects.get(company="Muster Druckerei GmbH")
        self.assertEqual(org.contact_type, "organization")
        self.assertEqual(org.full_name, "Muster Druckerei GmbH")

        Address.objects.create(person=org, label="Hauptsitz", street="Industriestr. 5", postal_code="71546", city="Aspach")
        Document.objects.create(title="Geheimer Lieferantenvertrag", topic="person", person=org)

        # 2. Filters: contact_type, letter, visibility, cards view
        r_org = self.client.get("/domain/persons/?contact_type=organization&letter=M&visibility=public&view=cards")
        self.assertEqual(r_org.status_code, 200)
        self.assertContains(r_org, "Muster Druckerei GmbH")
        self.assertContains(r_org, "71546 Aspach")

        # 3. 360° Drawer for admin shows address & sensitive doc
        r_drw_adm = self.client.get(f"/domain/persons/{org.id}/drawer/")
        self.assertEqual(r_drw_adm.status_code, 200)
        self.assertContains(r_drw_adm, "Industriestr. 5")
        self.assertContains(r_drw_adm, "Geheimer Lieferantenvertrag")

        # 4. 360° Drawer for non-sensitive reader hides sensitive person doc
        g_read, _ = Group.objects.get_or_create(name="Schriftführer")
        DomainGroupPermission.objects.update_or_create(group=g_read, module_key="persons", defaults={"access_level": "read"})
        u_read = User.objects.create_user(username="drawer_reader", password="pw")
        u_read.groups.add(g_read)
        self.client.force_login(u_read)
        r_drw_read = self.client.get(f"/domain/persons/{org.id}/drawer/")
        self.assertEqual(r_drw_read.status_code, 200)
        self.assertContains(r_drw_read, "Industriestr. 5")
        self.assertNotContains(r_drw_read, "Geheimer Lieferantenvertrag")

        # 5. Single & bulk vCard export
        r_vcf = self.client.get(f"/domain/persons/{org.id}/vcard/")
        self.assertEqual(r_vcf.status_code, 200)
        self.assertIn("text/vcard", r_vcf["Content-Type"])
        vcf_txt = r_vcf.content.decode("utf-8")
        self.assertIn("BEGIN:VCARD", vcf_txt)
        self.assertIn("FN:Muster Druckerei GmbH", vcf_txt)
        self.assertIn("Industriestr. 5", vcf_txt)
        self.assertIn("END:VCARD", vcf_txt)

        r_bulk = self.client.get(f"/domain/persons/vcard/?ids={org.id}")
        self.assertEqual(r_bulk.status_code, 200)
        self.assertIn("FN:Muster Druckerei GmbH", r_bulk.content.decode("utf-8"))

    def test_markdown_document_preview_rendering_and_xss_protection(self):
        from io import BytesIO
        from domain_kit.preview import render_document_preview

        md_src = (
            "# Vereinssatzung\n\n"
            "Ein Absatz mit **Fett**, *Kursiv*, ~~Alt~~ und `code_var`.\n\n"
            "## Aufgaben\n"
            "- [x] Erledigt\n"
            "- [ ] Offen\n\n"
            "> Wichtiger Hinweis\n\n"
            "| Punkt | Wert |\n"
            "| --- | --- |\n"
            "| Beitrag | **25 EUR** |\n\n"
            "```python\n"
            "print('<ok>')\n"
            "```\n\n"
            "[Website](https://example.org) und [Evil](javascript:alert(1)) und <script>alert(1)</script>\n"
        ).encode("utf-8")

        res = render_document_preview(BytesIO(md_src), filename="satzung.md")
        self.assertEqual(res["ext"], ".md")
        out = res["html"]
        self.assertIn('<article class="ds-md-preview text-start">', out)
        self.assertIn("<h1>Vereinssatzung</h1>", out)
        self.assertIn("<strong>Fett</strong>", out)
        self.assertIn("<em>Kursiv</em>", out)
        self.assertIn("<del>Alt</del>", out)
        self.assertIn("<code>code_var</code>", out)
        self.assertIn("<h2>Aufgaben</h2>", out)
        self.assertIn('type="checkbox"', out)
        self.assertIn("<blockquote>Wichtiger Hinweis</blockquote>", out)
        self.assertIn("<table ", out)
        self.assertIn("<td><strong>25 EUR</strong></td>", out)
        self.assertIn('<pre class="ds-md-code"><code>print(&#x27;&lt;ok&gt;&#x27;)</code></pre>', out)
        self.assertIn('<a href="https://example.org" target="_blank" rel="noopener noreferrer">Website</a>', out)
        self.assertNotIn("javascript:alert", out)
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", out)

        res_ext = render_document_preview(BytesIO(b"## Untertitel"), filename="info.markdown")
        self.assertEqual(res_ext["ext"], ".markdown")
        self.assertIn("<h2>Untertitel</h2>", res_ext["html"])

        # Safe inline <img> tags with width/height/valign + XSS attribute stripping
        img_md = (
            '# <img src="/media/design_studio/media/img/logo.webp" width="48" height="48" valign="middle" alt="Logo"> Sammlungsverwaltung\n\n'
            '<img src="/media/ok.png" onerror="alert(1)" style="position:fixed" alt="Safe">\n'
            '<img src="javascript:alert(1)" alt="Blocked">\n'
        ).encode("utf-8")
        res_img = render_document_preview(BytesIO(img_md), filename="logo.md")["html"]
        self.assertIn('<img src="/media/design_studio/media/img/logo.webp" alt="Logo" width="48" height="48" class="ds-md-inline-img" style="vertical-align: middle;" loading="lazy">', res_img)
        self.assertIn("Sammlungsverwaltung</h1>", res_img)
        self.assertIn('<img src="/media/ok.png" alt="Safe" class="img-fluid rounded my-2" loading="lazy">', res_img)
        self.assertNotIn("onerror", res_img)
        self.assertNotIn("position:fixed", res_img)
        self.assertNotIn("javascript:alert", res_img)

    def test_document_inline_edit_backups_restore_and_cleanup(self):
        import json
        from django.core.files.uploadedfile import SimpleUploadedFile
        from domain_kit.models import DocumentBackup, DomainGroupPermission

        doc_md = Document.objects.create(
            title="Protokoll",
            topic="general",
            file=SimpleUploadedFile("protokoll.md", b"# Stand 1\n\nUrsprungstext", content_type="text/markdown"),
            file_name="protokoll.md",
            extracted_text="Stand 1 Ursprungstext",
        )
        doc_pdf = Document.objects.create(
            title="Scan",
            topic="general",
            file=SimpleUploadedFile("scan.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf"),
            file_name="scan.pdf",
        )

        # 1. Admin sees can_edit=True for .md and False for .pdf
        self.client.force_login(self.admin)
        r_prev = self.client.get(f"/domain/documents/{doc_md.id}/preview/")
        self.assertEqual(r_prev.status_code, 200)
        d_prev = r_prev.json()
        self.assertTrue(d_prev["can_edit"])
        self.assertIn("# Stand 1", d_prev["raw_content"])
        self.assertEqual(d_prev["backups"], [])

        r_pdf = self.client.get(f"/domain/documents/{doc_pdf.id}/preview/")
        self.assertFalse(r_pdf.json()["can_edit"])

        # 2. Save new content -> creates automatic DocumentBackup of old content + updates extracted_text
        r_save = self.client.post(
            f"/domain/documents/{doc_md.id}/edit-content/",
            data=json.dumps({"action": "save", "content": "# Stand 2\n\n**Geaendert**"}),
            content_type="application/json",
        )
        self.assertEqual(r_save.status_code, 200)
        d_save = r_save.json()
        self.assertIn("<h1>Stand 2</h1>", d_save["html"])
        self.assertIn("<strong>Geaendert</strong>", d_save["html"])
        self.assertEqual(len(d_save["backups"]), 1)
        doc_md.refresh_from_db()
        self.assertIn("Geaendert", doc_md.extracted_text)
        backup_id = d_save["backups"][0]["id"]
        self.assertIn("Ursprungstext", DocumentBackup.objects.get(pk=backup_id).content)

        # 3. Restore backup -> restores Stand 1 and creates backup of Stand 2
        r_rest = self.client.post(
            f"/domain/documents/{doc_md.id}/edit-content/",
            data=json.dumps({"action": "restore", "backup_id": backup_id}),
            content_type="application/json",
        )
        self.assertEqual(r_rest.status_code, 200)
        d_rest = r_rest.json()
        self.assertIn("<h1>Stand 1</h1>", d_rest["html"])
        self.assertEqual(len(d_rest["backups"]), 2)

        # 4. Delete single backup & purge remaining backups
        r_del = self.client.post(
            f"/domain/documents/{doc_md.id}/edit-content/",
            data=json.dumps({"action": "delete_backup", "backup_id": backup_id}),
            content_type="application/json",
        )
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(len(r_del.json()["backups"]), 1)

        r_purge = self.client.post(
            f"/domain/documents/{doc_md.id}/edit-content/",
            data=json.dumps({"action": "purge_backups"}),
            content_type="application/json",
        )
        self.assertEqual(r_purge.status_code, 200)
        self.assertEqual(r_purge.json()["backups"], [])
        self.assertEqual(DocumentBackup.objects.filter(document=doc_md).count(), 0)

        # 5. Global purge action in documents page
        DocumentBackup.objects.create(document=doc_md, file_name="protokoll.md", content="old")
        r_docs = self.client.get("/domain/documents/")
        self.assertContains(r_docs, "Sicherungen bereinigen (1)")
        r_global_purge = self.client.post("/domain/documents/", {"action": "purge_all_doc_backups"})
        self.assertEqual(r_global_purge.status_code, 302)
        self.assertEqual(DocumentBackup.objects.count(), 0)

        # 6. Read-only user cannot edit
        g_ro, _ = Group.objects.get_or_create(name="DocLeser")
        DomainGroupPermission.objects.update_or_create(group=g_ro, module_key="documents", defaults={"access_level": "read"})
        u_ro = User.objects.create_user(username="doc_ro", password="pw")
        u_ro.groups.add(g_ro)
        self.client.force_login(u_ro)
        self.assertFalse(self.client.get(f"/domain/documents/{doc_md.id}/preview/").json()["can_edit"])
        r_forb = self.client.post(
            f"/domain/documents/{doc_md.id}/edit-content/",
            data=json.dumps({"action": "save", "content": "hack"}),
            content_type="application/json",
        )
        self.assertEqual(r_forb.status_code, 403)


if __name__ == "__main__":
    from django.test.runner import DiscoverRunner
    call_command("migrate", verbosity=0)
    runner = DiscoverRunner(verbosity=2)
    sys.exit(bool(runner.run_tests(["tests.test_domain_kit"])))
