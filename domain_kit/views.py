from decimal import Decimal, InvalidOperation
import json
import mimetypes

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.db.models import Q, Sum
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from .extractors import extract_text_from_file
from .preview import (
    MAX_EDIT_BYTES,
    is_editable_text_filename,
    read_editable_text,
    render_document_preview,
)
from .models import (
    ACCESS_CHOICES,
    MODULE_CHOICES,
    PURPOSE_CHOICES,
    Address,
    AssetItem,
    Category,
    Document,
    DocumentBackup,
    DomainGroupPermission,
    DomainModuleSettings,
    Person,
    Role,
    Status,
    Unit,
)
from .services import (
    count_module_data,
    ensure_group_permission_rows,
    get_module_access,
    get_user_module_map,
    purge_module_data,
    seed_domain_defaults,
)


def _to_int(val, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _to_dec(val, default="0.00") -> Decimal:
    try:
        return Decimal(str(val or default).replace(",", "."))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def _maybe_grid_export(request, queryset, fields, filename: str):
    exp = (request.GET.get("export") or "").strip().lower()
    if exp not in ("csv", "json"):
        return None
    try:
        from grid_kit.mixins import export_queryset_csv, export_queryset_json
    except ImportError:
        return None
    if exp == "csv":
        return export_queryset_csv(queryset, fields, filename=f"{filename}.csv")
    return export_queryset_json(queryset, fields, filename=f"{filename}.json")


def _fk_or_none(model_cls, val):
    try:
        return model_cls.objects.filter(pk=int(val)).first() if val else None
    except (TypeError, ValueError):
        return None


def _save_document_from_request(request, doc: Document, default_topic: str = "general", allowed_topics=None, uploaded_file=None):
    uploaded = uploaded_file if uploaded_file is not None else request.FILES.get("file")
    raw_title = (request.POST.get("title") or "").strip()
    if not raw_title and uploaded:
        raw_title = uploaded.name
    doc.title = (raw_title or "Dokument")[:160]
    tp = request.POST.get("topic", default_topic)
    valid_topics = allowed_topics or ("person", "asset", "contract", "inventory", "account", "finance", "general")
    doc.topic = tp if tp in valid_topics else default_topic
    if uploaded:
        doc.file = uploaded
        doc.file_name = uploaded.name[:180]
        try:
            doc.extracted_text = extract_text_from_file(uploaded, uploaded.name)
        except Exception:
            doc.extracted_text = ""
        try:
            uploaded.seek(0)
        except Exception:
            pass
    elif request.POST.get("file_name"):
        doc.file_name = request.POST.get("file_name", "").strip()[:180]
    doc.file_url = (request.POST.get("file_url") or "").strip()[:255]
    doc.category = _fk_or_none(Category, request.POST.get("category_id"))
    doc.status = _fk_or_none(Status, request.POST.get("status_id"))
    doc.person = _fk_or_none(Person, request.POST.get("person_id"))
    doc.asset = _fk_or_none(AssetItem, request.POST.get("asset_id"))
    doc.amount = _to_dec(request.POST.get("amount"))
    doc.unit = _fk_or_none(Unit, request.POST.get("unit_id"))
    doc.document_date = request.POST.get("document_date") or None
    doc.valid_until = request.POST.get("valid_until") or None
    doc.tags = (request.POST.get("tags") or "").strip()[:160]
    doc.notes = (request.POST.get("notes") or "").strip()
    if "is_public" in request.POST or "is_public_present" in request.POST:
        doc.is_public = bool(request.POST.get("is_public"))
    doc.save()
    return doc


def _create_documents_from_request(request, default_topic: str = "general", allowed_topics=None):
    files = request.FILES.getlist("file")
    if not files:
        return [_save_document_from_request(request, Document(topic=default_topic), default_topic=default_topic, allowed_topics=allowed_topics)]
    docs = []
    raw_title = (request.POST.get("title") or "").strip()
    for f in files:
        doc = Document(topic=default_topic)
        _save_document_from_request(request, doc, default_topic=default_topic, allowed_topics=allowed_topics, uploaded_file=f)
        if len(files) > 1 and raw_title:
            doc.title = f"{raw_title} — {f.name}"[:160]
            doc.save(update_fields=["title"])
        docs.append(doc)
    return docs


def _doc_ajax_or_redirect(request, docs, redirect_to: str, msg: str):
    doc_list = docs if isinstance(docs, list) else [docs]
    first = doc_list[0]
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({
            "status": "ok",
            "id": first.id,
            "ids": [d.id for d in doc_list],
            "count": len(doc_list),
            "title": first.title,
            "file_name": first.file_name,
            "message": msg,
        })
    messages.success(request, msg)
    return redirect(redirect_to)


def _get_membership_tariffs():
    try:
        from django.apps import apps
        if not apps.is_installed("finance_kit"):
            return []
        from finance_kit.models import MembershipTariff
        return list(MembershipTariff.objects.filter(is_active=True).order_by("sort_order", "name"))
    except Exception:
        return []


def _get_person_fee_history(person_id):
    try:
        from django.apps import apps
        if not apps.is_installed("finance_kit"):
            return []
        from finance_kit.models import MembershipFee
        return list(
            MembershipFee.objects.filter(person_ref=f"person:{person_id}")
            .select_related("ledger_entry")
            .order_by("-year", "-id")
        )
    except Exception:
        return []


@login_required
def persons_page_view(request):
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("persons"):
        messages.warning(request, "Das Modul Personen ist in den Einstellungen deaktiviert.")
        return redirect("domain_kit:settings" if (getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)) else "/")
    access = get_module_access(request.user, "persons")
    if access == "none":
        return HttpResponseForbidden("Kein Zugriff auf Modul Personen.")
    can_write = access == "write"
    mod_map = get_user_module_map(request.user)
    active_tab = request.GET.get("tab", "persons")

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff auf Personen verweigert.")
        action = request.POST.get("action", "")

        if action in ("create_person", "update_person"):
            person = get_object_or_404(Person, pk=request.POST.get("pk")) if action == "update_person" else Person()
            ctype = (request.POST.get("contact_type") or "person").strip()
            person.contact_type = ctype if ctype in ("person", "organization") else "person"
            person.salutation = (request.POST.get("salutation") or "").strip()[:30]
            person.title_prefix = (request.POST.get("title_prefix") or "").strip()[:40]
            person.company = (request.POST.get("company") or "").strip()[:120]
            raw_fn = (request.POST.get("first_name") or "").strip()[:80]
            raw_ln = (request.POST.get("last_name") or "").strip()[:80]
            if person.contact_type == "organization":
                person.first_name = raw_fn
                person.last_name = raw_ln
                if not person.company and (raw_fn or raw_ln):
                    person.company = f"{raw_fn} {raw_ln}".strip()[:120]
                elif not person.company:
                    person.company = "Neue Organisation"
            else:
                person.first_name = raw_fn or "Neu"
                person.last_name = raw_ln
            display_name = (request.POST.get("display_name") or "").strip()[:140]
            if not display_name and action == "create_person":
                display_name = (
                    person.company if (person.contact_type == "organization" and person.company)
                    else f"{person.first_name} {person.last_name}".strip()
                )[:140]
            person.display_name = display_name
            person.email = (request.POST.get("email") or "").strip()[:140]
            person.phone = (request.POST.get("phone") or "").strip()[:60]
            person.mobile = (request.POST.get("mobile") or "").strip()[:60]
            person.department = (request.POST.get("department") or "").strip()[:100]
            person.job_title = (request.POST.get("job_title") or "").strip()[:100]
            person.birth_date = request.POST.get("birth_date") or None
            person.website = (request.POST.get("website") or "").strip()[:200]
            person.is_public = bool(request.POST.get("is_public"))
            person.tax_id = (request.POST.get("tax_id") or "").strip()[:60]
            if request.FILES.get("photo"):
                person.photo = request.FILES["photo"]
            elif request.POST.get("remove_photo") == "1":
                person.photo = None
            person.category = _fk_or_none(Category, request.POST.get("category_id"))
            person.status = _fk_or_none(Status, request.POST.get("status_id"))
            person.responsible_person = _fk_or_none(Person, request.POST.get("responsible_id"))
            person.notes = (request.POST.get("notes") or "").strip()
            person.bio = (request.POST.get("bio") or "").strip()
            if "membership_fields_present" in request.POST:
                m_status = (request.POST.get("membership_status") or "none").strip()
                if m_status not in ("none", "active", "paused", "former"):
                    m_status = "none"
                person.membership_status = m_status
                person.membership_tariff_slug = (request.POST.get("membership_tariff_slug") or "").strip()[:80]
                raw_custom_fee = (request.POST.get("custom_fee_amount") or "").strip().replace(",", ".")
                if raw_custom_fee:
                    try:
                        from decimal import Decimal
                        person.custom_fee_amount = Decimal(raw_custom_fee)
                    except Exception:
                        pass
                else:
                    person.custom_fee_amount = None
                person.member_since = request.POST.get("member_since") or None
                person.member_until = request.POST.get("member_until") or None
                fam_primary = _fk_or_none(Person, request.POST.get("family_primary_person_id"))
                person.family_primary_person = fam_primary if (fam_primary is None or fam_primary.pk != person.pk) else None
                person.sepa_mandate_active = bool(request.POST.get("sepa_mandate_active"))
                person.iban = "".join((request.POST.get("iban") or "").upper().split())[:40]
                person.bic = "".join((request.POST.get("bic") or "").upper().split())[:20]
                person.account_holder = (request.POST.get("account_holder") or "").strip()[:140]
                person.sepa_mandate_ref = (request.POST.get("sepa_mandate_ref") or "").strip()[:64]
                person.sepa_mandate_date = request.POST.get("sepa_mandate_date") or None
            person.save()
            if person.sepa_mandate_active and person.iban and not person.sepa_mandate_ref:
                person.sepa_mandate_ref = f"M-{person.id:05d}"
                person.save(update_fields=["sepa_mandate_ref"])
            role_ids = [int(r) for r in request.POST.getlist("role_ids") if str(r).isdigit()]
            if role_ids or "role_ids_present" in request.POST:
                person.roles.set(Role.objects.filter(pk__in=role_ids))
            if person.membership_status == "active":
                m_role, _ = Role.objects.get_or_create(name="Mitglied")
                person.roles.add(m_role)

            from design_studio.permissions import get_role_group_names, user_has_role

            can_logins = user_has_role(request.user, "hr")
            created_login_info = ""
            if can_logins:
                User = get_user_model()
                if "user_id" in request.POST:
                    target_u = _fk_or_none(User, request.POST.get("user_id"))
                    if target_u is None or request.user.is_superuser or (not target_u.is_superuser and not target_u.is_staff):
                        person.user = target_u
                        person.save(update_fields=["user"])
                if request.POST.get("create_login") == "1" and person.user is None:
                    from django.utils.crypto import get_random_string
                    from django.utils.text import slugify

                    raw_un = (request.POST.get("new_username") or f"{person.first_name}.{person.last_name}").strip()
                    for src, dst in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"), ("Ä", "ae"), ("Ö", "oe"), ("Ü", "ue")):
                        raw_un = raw_un.replace(src, dst)
                    base_un = slugify(raw_un.replace(".", "-")).replace("-", ".").strip(".") or "mitglied"
                    while ".." in base_un:
                        base_un = base_un.replace("..", ".")
                    uname = base_un[:30]
                    idx = 2
                    while User.objects.filter(username=uname).exists():
                        uname = f"{base_un[:25]}{idx}"
                        idx += 1
                    raw_pw = (request.POST.get("new_password") or "").strip() or get_random_string(10)
                    u = User.objects.create_user(
                        username=uname,
                        email=person.email,
                        password=raw_pw,
                        first_name=person.first_name[:30],
                        last_name=person.last_name[:30],
                        is_staff=False,
                    )
                    person.user = u
                    person.save(update_fields=["user"])
                    created_login_info = f" · Login „{uname}“ (Start-Passwort: {raw_pw})"
                elif person.user is not None:
                    u = person.user
                    can_mutate_target = request.user.is_superuser or (not u.is_superuser and (request.user.is_staff or not u.is_staff))
                    new_pw = (request.POST.get("new_password") or "").strip()
                    if new_pw and can_mutate_target and (request.user.is_superuser or not u.is_superuser):
                        u.set_password(new_pw)
                        u.save(update_fields=["password"])
                    if "user_active_present" in request.POST and u.id != request.user.id and can_mutate_target and not u.is_superuser:
                        u.is_active = bool(request.POST.get("user_is_active"))
                        u.save(update_fields=["is_active"])

                if person.user is not None and "auth_group_ids_present" in request.POST and not person.user.is_superuser:
                    gids = [int(g) for g in request.POST.getlist("auth_group_ids") if str(g).isdigit()]
                    qs_groups = Group.objects.filter(pk__in=gids)
                    if not (request.user.is_superuser or request.user.is_staff):
                        restricted = set(get_role_group_names("management")) | set(get_role_group_names("finance"))
                        qs_groups = qs_groups.exclude(name__in=restricted)
                    person.user.groups.set(qs_groups)

            messages.success(request, f"Person gespeichert.{created_login_info}")
            return redirect(f"{request.path}?tab=persons")

        if action == "delete_person":
            Person.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Person gelöscht.")
            return redirect(f"{request.path}?tab=persons")

        if action in ("create_address", "update_address"):
            addr = get_object_or_404(Address, pk=request.POST.get("pk")) if action == "update_address" else Address()
            addr.person = _fk_or_none(Person, request.POST.get("person_id"))
            addr.label = (request.POST.get("label") or "Hauptadresse").strip()[:80]
            addr.street = (request.POST.get("street") or "").strip()[:140]
            addr.address_addition = (request.POST.get("address_addition") or "").strip()[:140]
            addr.postal_code = (request.POST.get("postal_code") or "").strip()[:24]
            addr.city = (request.POST.get("city") or "").strip()[:80]
            addr.state = (request.POST.get("state") or "").strip()[:80]
            addr.country = (request.POST.get("country") or "Deutschland").strip()[:60]
            addr.phone = (request.POST.get("phone") or "").strip()[:60]
            addr.email = (request.POST.get("email") or "").strip()[:140]
            addr.category = _fk_or_none(Category, request.POST.get("category_id"))
            addr.is_primary = bool(request.POST.get("is_primary"))
            addr.notes = (request.POST.get("notes") or "").strip()[:200]
            addr.save()
            messages.success(request, "Adresse gespeichert.")
            next_tab = (request.POST.get("next_tab") or "addresses").strip()
            if next_tab not in ("persons", "addresses", "documents"):
                next_tab = "addresses"
            return redirect(f"{request.path}?tab={next_tab}")

        if action == "delete_address":
            Address.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Adresse gelöscht.")
            return redirect(f"{request.path}?tab=addresses")

        if action == "create_doc":
            docs = _create_documents_from_request(request, default_topic="person", allowed_topics=("person",))
            return _doc_ajax_or_redirect(request, docs, f"{request.path}?tab=documents", f"{len(docs)} Dokument(e) gespeichert.")
        if action == "update_doc":
            doc = get_object_or_404(Document, pk=request.POST.get("pk"))
            _save_document_from_request(request, doc, default_topic="person", allowed_topics=("person",))
            return _doc_ajax_or_redirect(request, doc, f"{request.path}?tab=documents", "Dokument zum Thema Personen gespeichert.")

        if action == "delete_doc":
            Document.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Dokument gelöscht.")
            return redirect(f"{request.path}?tab=documents")

        if action == "create_person_contract":
            person = get_object_or_404(Person, pk=request.POST.get("person_id"))
            title = (request.POST.get("title") or "").strip()[:140] or f"Vertrag {person.full_name}"
            contract = AssetItem.objects.create(
                asset_type="contract",
                title=title,
                person=person,
                quantity=_to_dec(request.POST.get("quantity")),
                billing_interval=(request.POST.get("billing_interval") or "").strip()[:32],
                start_date=request.POST.get("start_date") or None,
                end_date=request.POST.get("end_date") or None,
                status=_fk_or_none(Status, request.POST.get("status_id")),
                notes=(request.POST.get("notes") or "").strip(),
            )
            if request.FILES.get("contract_file"):
                up = request.FILES["contract_file"]
                Document.objects.create(
                    title=title[:160],
                    file=up,
                    file_name=up.name[:180],
                    topic="contract",
                    person=person,
                    asset=contract,
                    amount=contract.quantity,
                    document_date=contract.start_date,
                )
            messages.success(request, f"Vertrag „{contract.title}“ mit {person.full_name} verknüpft.")
            return redirect(f"{request.path}?tab=persons")

    base_persons_qs = Person.objects.select_related("category", "status", "responsible_person", "user").prefetch_related(
        "roles", "addresses__category", "assets__status", "documents", "user__groups"
    )
    all_persons_list = list(base_persons_qs)
    available_letters = sorted({
        (
            (p.company or p.display_name or p.last_name or p.first_name or "")[:1].upper()
            if p.contact_type == "organization"
            else (p.last_name or p.first_name or p.display_name or "")[:1].upper()
        )
        for p in all_persons_list
        if (
            (p.company or p.display_name or p.last_name or p.first_name or "")[:1].isalpha()
            if p.contact_type == "organization"
            else (p.last_name or p.first_name or p.display_name or "")[:1].isalpha()
        )
    })

    persons = base_persons_qs
    category_filter = (request.GET.get("category") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    role_filter = (request.GET.get("role") or "").strip()
    visibility_filter = (request.GET.get("visibility") or "").strip()
    contact_type_filter = (request.GET.get("contact_type") or "").strip()
    membership_filter = (request.GET.get("membership") or "").strip()
    tariff_filter = (request.GET.get("tariff") or "").strip()
    letter_filter = (request.GET.get("letter") or "").strip().upper()[:1]
    sort_by = (request.GET.get("sort") or "name").strip()
    view_mode = (request.GET.get("view") or "list").strip()
    if view_mode not in ("list", "cards"):
        view_mode = "list"
    q = (request.GET.get("q") or "").strip()
    if category_filter.isdigit():
        persons = persons.filter(category_id=int(category_filter))
    if status_filter.isdigit():
        persons = persons.filter(status_id=int(status_filter))
    if role_filter.isdigit():
        persons = persons.filter(roles__id=int(role_filter))
    if visibility_filter == "public":
        persons = persons.filter(is_public=True)
    elif visibility_filter == "internal":
        persons = persons.filter(is_public=False)
    if contact_type_filter in ("person", "organization"):
        persons = persons.filter(contact_type=contact_type_filter)
    if membership_filter in ("none", "active", "paused", "former"):
        persons = persons.filter(membership_status=membership_filter)
    if tariff_filter:
        persons = persons.filter(membership_tariff_slug=tariff_filter)
    if letter_filter and letter_filter.isalpha():
        persons = persons.filter(
            Q(contact_type="person", last_name__istartswith=letter_filter)
            | Q(contact_type="person", last_name="", first_name__istartswith=letter_filter)
            | Q(contact_type="organization", company__istartswith=letter_filter)
            | Q(contact_type="organization", company="", display_name__istartswith=letter_filter)
        )
    if q:
        persons = persons.filter(
            Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(display_name__icontains=q)
            | Q(company__icontains=q)
            | Q(department__icontains=q)
            | Q(job_title__icontains=q)
            | Q(email__icontains=q)
            | Q(phone__icontains=q)
            | Q(mobile__icontains=q)
            | Q(addresses__city__icontains=q)
            | Q(addresses__postal_code__icontains=q)
            | Q(roles__name__icontains=q)
        ).distinct()
    if sort_by == "company":
        persons = persons.order_by("company", "last_name", "first_name", "id")
    elif sort_by == "newest":
        persons = persons.order_by("-created_at", "-id")
    else:
        sort_by = "name"
        persons = persons.order_by("last_name", "first_name", "company", "id")

    exp_resp = _maybe_grid_export(
        request,
        persons,
        ["id", "contact_type", "first_name", "last_name", "company", "email", "phone", "mobile", "category__name", "status__name"],
        "personen",
    )
    if exp_resp is not None:
        return exp_resp

    addresses_all = Address.objects.select_related("person", "category")
    addresses = addresses_all
    addr_q = (request.GET.get("addr_q") or "").strip()
    addr_category = (request.GET.get("addr_category") or "").strip()
    addr_standalone = request.GET.get("addr_standalone") == "1"
    addr_view = (request.GET.get("addr_view") or "cards").strip()
    if addr_view not in ("cards", "table"):
        addr_view = "cards"
    if addr_category.isdigit():
        addresses = addresses.filter(category_id=int(addr_category))
    if addr_standalone:
        addresses = addresses.filter(person__isnull=True)
    if addr_q:
        addresses = addresses.filter(
            Q(label__icontains=addr_q)
            | Q(street__icontains=addr_q)
            | Q(postal_code__icontains=addr_q)
            | Q(city__icontains=addr_q)
            | Q(person__first_name__icontains=addr_q)
            | Q(person__last_name__icontains=addr_q)
            | Q(person__company__icontains=addr_q)
        )

    can_sensitive_docs = _can_access_sensitive_person_docs(request.user)
    if can_sensitive_docs:
        person_docs = Document.objects.filter(Q(topic="person") | Q(person__isnull=False)).select_related(
            "category", "status", "person", "unit"
        )
    else:
        person_docs = Document.objects.none()

    can_manage_logins = (
        request.user.is_superuser
        or request.user.is_staff
        or request.user.groups.filter(name__in=("Leitung / Vorstand", "Vorstand", "Personalverantwortlicher")).exists()
    )

    return render(
        request,
        "domain_kit/persons.html",
        {
            "active_tab": active_tab,
            "can_write": can_write,
            "persons": persons,
            "all_persons": all_persons_list,
            "addresses": addresses,
            "person_docs": person_docs,
            "can_sensitive_docs": can_sensitive_docs,
            "category_filter": category_filter,
            "status_filter": status_filter,
            "role_filter": role_filter,
            "visibility_filter": visibility_filter,
            "contact_type_filter": contact_type_filter,
            "membership_filter": membership_filter,
            "tariff_filter": tariff_filter,
            "membership_tariffs": _get_membership_tariffs(),
            "tariff_map": {t.slug: t for t in _get_membership_tariffs()},
            "letter_filter": letter_filter,
            "available_letters": available_letters,
            "sort_by": sort_by,
            "view_mode": view_mode,
            "addr_q": addr_q,
            "addr_category": addr_category,
            "addr_standalone": addr_standalone,
            "addr_view": addr_view,
            "q": q,
            "person_categories": Category.for_purpose("person", "general"),
            "address_categories": Category.for_purpose("address", "location", "general"),
            "doc_categories": Category.for_purpose("document", "general"),
            "person_statuses": (
                Status.objects.filter(scope="person").order_by("position", "id")
                if Status.objects.filter(scope="person").exists()
                else Status.for_scope("person")
            ),
            "statuses": Status.for_scope("document"),
            "roles": Role.objects.all(),
            "units": Unit.objects.all(),
            "auth_users": get_user_model().objects.order_by("username"),
            "auth_groups": Group.objects.all().order_by("name"),
            "can_manage_logins": can_manage_logins,
            "kpi_persons_total": persons.count(),
            "kpi_roles_total": Role.objects.count(),
            "kpi_addresses_total": addresses_all.count(),
            "kpi_docs_total": person_docs.count(),
            "mod_map": mod_map,
        },
    )


def _vcard_escape(val: str) -> str:
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _build_vcard_for_person(p: Person) -> str:
    lines = ["BEGIN:VCARD", "VERSION:3.0"]
    fn = p.full_name
    lines.append(f"FN:{_vcard_escape(fn)}")
    if p.contact_type == "organization":
        lines.append(f"N:{_vcard_escape(p.company or fn)};;;;")
        lines.append(f"ORG:{_vcard_escape(p.company or fn)}")
    else:
        lines.append(f"N:{_vcard_escape(p.last_name)};{_vcard_escape(p.first_name)};;{_vcard_escape(p.title_prefix)};")
        if p.company:
            org = f"{_vcard_escape(p.company)};{_vcard_escape(p.department)}" if p.department else _vcard_escape(p.company)
            lines.append(f"ORG:{org}")
    if p.job_title:
        lines.append(f"TITLE:{_vcard_escape(p.job_title)}")
    if p.email:
        lines.append(f"EMAIL;TYPE=INTERNET:{_vcard_escape(p.email)}")
    if p.phone:
        lines.append(f"TEL;TYPE=WORK,VOICE:{_vcard_escape(p.phone)}")
    if p.mobile:
        lines.append(f"TEL;TYPE=CELL:{_vcard_escape(p.mobile)}")
    if p.website:
        lines.append(f"URL:{_vcard_escape(p.website)}")
    if p.birth_date:
        lines.append(f"BDAY:{p.birth_date.strftime('%Y-%m-%d')}")
    for addr in p.addresses.all():
        street_full = f"{addr.street} {addr.address_addition}".strip()
        lines.append(
            f"ADR;TYPE=WORK:;;{_vcard_escape(street_full)};{_vcard_escape(addr.city)};"
            f"{_vcard_escape(addr.state)};{_vcard_escape(addr.postal_code)};{_vcard_escape(addr.country)}"
        )
    if p.notes:
        lines.append(f"NOTE:{_vcard_escape(p.notes[:400])}")
    lines.append("END:VCARD")
    return "\r\n".join(lines) + "\r\n"


@login_required
def person_drawer_view(request, pk):
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("persons"):
        return HttpResponseForbidden("Modul Personen ist deaktiviert.")
    access = get_module_access(request.user, "persons")
    if access == "none":
        return HttpResponseForbidden("Kein Zugriff auf Modul Personen.")
    can_write = access == "write"
    mod_map = get_user_module_map(request.user)
    person = get_object_or_404(
        Person.objects.select_related("category", "status", "responsible_person", "family_primary_person", "user").prefetch_related(
            "roles", "addresses__category", "assets__status", "documents", "user__groups", "family_members"
        ),
        pk=pk,
    )
    can_sensitive_docs = _can_access_sensitive_person_docs(request.user)
    person_docs = list(person.documents.all()) if can_sensitive_docs else []
    person_contracts = [a for a in person.assets.all() if a.asset_type == "contract"] if mod_map.get("contracts", {}).get("can_read") else []
    tariffs = _get_membership_tariffs()
    membership_tariff = next((t for t in tariffs if t.slug == person.membership_tariff_slug), None)
    person_fees = _get_person_fee_history(person.id)
    can_manage_logins = (
        request.user.is_superuser
        or request.user.is_staff
        or request.user.groups.filter(name__in=("Leitung / Vorstand", "Vorstand", "Personalverantwortlicher")).exists()
    )
    return render(
        request,
        "domain_kit/partials/_person_drawer.html",
        {
            "p": person,
            "can_write": can_write,
            "mod_map": mod_map,
            "can_sensitive_docs": can_sensitive_docs,
            "person_docs": person_docs,
            "person_contracts": person_contracts,
            "membership_tariff": membership_tariff,
            "person_fees": person_fees,
            "family_members": list(person.family_members.all()),
            "can_manage_logins": can_manage_logins,
            "address_categories": Category.for_purpose("address", "location", "general"),
        },
    )


@login_required
def person_vcard_view(request, pk):
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("persons") or get_module_access(request.user, "persons") == "none":
        return HttpResponseForbidden("Kein Zugriff auf Modul Personen.")
    person = get_object_or_404(Person.objects.prefetch_related("addresses"), pk=pk)
    vcf = _build_vcard_for_person(person)
    safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in person.full_name).strip("_") or f"kontakt_{person.pk}"
    resp = HttpResponse(vcf.encode("utf-8"), content_type="text/vcard; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{safe_name[:60]}.vcf"'
    return resp


@login_required
def persons_bulk_vcard_view(request):
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("persons") or get_module_access(request.user, "persons") == "none":
        return HttpResponseForbidden("Kein Zugriff auf Modul Personen.")
    qs = Person.objects.prefetch_related("addresses").order_by("last_name", "first_name", "company", "id")
    raw_ids = (request.GET.get("ids") or "").strip()
    if raw_ids:
        ids = [int(x) for x in raw_ids.split(",") if x.strip().isdigit()]
        if ids:
            qs = qs.filter(pk__in=ids)
    chunks = [_build_vcard_for_person(p) for p in qs[:500]]
    resp = HttpResponse("".join(chunks).encode("utf-8"), content_type="text/vcard; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="kontakte.vcf"'
    return resp


@login_required
def assets_page_view(request):
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("assets"):
        messages.warning(request, "Das Modul Assets ist in den Einstellungen deaktiviert.")
        return redirect("domain_kit:settings" if (getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)) else "/")
    access = get_module_access(request.user, "assets")
    if access == "none":
        return HttpResponseForbidden("Kein Zugriff auf Modul Assets.")
    can_write = access == "write"
    mod_map = get_user_module_map(request.user)
    active_tab = request.GET.get("tab", "overview")
    type_to_mod = {"contract": "contracts", "inventory": "inventory", "resource": "inventory", "account": "accounts"}
    allowed_asset_types = [t for t, mk in type_to_mod.items() if mod_map.get(mk, {}).get("can_read")]

    if active_tab in type_to_mod and not mod_map.get(type_to_mod[active_tab], {}).get("can_read"):
        return HttpResponseForbidden("Kein Zugriff auf diesen Asset-Bereich.")
    if active_tab == "documents" and not mod_map.get("documents", {}).get("can_read"):
        return HttpResponseForbidden("Kein Zugriff auf Asset-Dokumente.")

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff auf Assets verweigert.")
        action = request.POST.get("action", "")

        if action in ("create_asset", "update_asset"):
            item = get_object_or_404(AssetItem, pk=request.POST.get("pk")) if action == "update_asset" else AssetItem()
            atype = request.POST.get("asset_type", "inventory")
            if atype not in ("contract", "inventory", "resource", "account"):
                atype = "inventory"
            if not mod_map.get(type_to_mod[atype], {}).get("can_write"):
                return HttpResponseForbidden("Schreibzugriff auf diesen Asset-Typ verweigert.")
            item.asset_type = atype
            item.title = (request.POST.get("title") or "Asset").strip()[:140]
            item.identifier = (request.POST.get("identifier") or "").strip()[:80]
            item.category = _fk_or_none(Category, request.POST.get("category_id"))
            item.status = _fk_or_none(Status, request.POST.get("status_id"))
            item.person = _fk_or_none(Person, request.POST.get("person_id"))
            if "address_id" in request.POST:
                item.address = _fk_or_none(Address, request.POST.get("address_id"))
            item.quantity = _to_dec(request.POST.get("quantity"))
            item.unit = _fk_or_none(Unit, request.POST.get("unit_id"))
            if "billing_interval" in request.POST:
                item.billing_interval = (request.POST.get("billing_interval") or "").strip()[:32]
            if "serial_number" in request.POST:
                item.serial_number = (request.POST.get("serial_number") or "").strip()[:80]
            item.institution = (request.POST.get("institution") or "").strip()[:120]
            if "start_date" in request.POST:
                item.start_date = request.POST.get("start_date") or None
            if "end_date" in request.POST:
                item.end_date = request.POST.get("end_date") or None
            item.notes = (request.POST.get("notes") or "").strip()
            item.save()
            messages.success(request, "Asset gespeichert.")
            default_tab = "inventory" if atype == "resource" else atype
            return redirect(f"{request.path}?tab={request.POST.get('return_tab') or default_tab}")

        if action == "delete_asset":
            ret_tab = request.POST.get("return_tab") or "overview"
            target = get_object_or_404(AssetItem, pk=request.POST.get("pk"))
            if not mod_map.get(type_to_mod.get(target.asset_type, "inventory"), {}).get("can_write"):
                return HttpResponseForbidden("Löschzugriff auf diesen Asset-Typ verweigert.")
            target.delete()
            messages.success(request, "Asset gelöscht.")
            return redirect(f"{request.path}?tab={ret_tab}")

        if action == "create_doc":
            docs = _create_documents_from_request(request, default_topic="asset", allowed_topics=("asset", "contract", "inventory", "account"))
            return _doc_ajax_or_redirect(request, docs, f"{request.path}?tab=documents", f"{len(docs)} Asset-Dokument(e) gespeichert.")
        if action == "update_doc":
            doc = get_object_or_404(Document, pk=request.POST.get("pk"))
            _save_document_from_request(request, doc, default_topic="asset", allowed_topics=("asset", "contract", "inventory", "account"))
            return _doc_ajax_or_redirect(request, doc, f"{request.path}?tab=documents", "Asset-Dokument gespeichert.")

        if action == "delete_doc":
            Document.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Dokument gelöscht.")
            return redirect(f"{request.path}?tab=documents")

    all_assets = AssetItem.objects.filter(asset_type__in=allowed_asset_types).select_related(
        "category", "status", "person", "address", "unit"
    )
    category_filter = (request.GET.get("category") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    q = (request.GET.get("q") or "").strip()
    if category_filter.isdigit():
        all_assets = all_assets.filter(category_id=int(category_filter))
    if status_filter.isdigit():
        all_assets = all_assets.filter(status_id=int(status_filter))
    if q:
        all_assets = all_assets.filter(
            Q(title__icontains=q) | Q(notes__icontains=q) | Q(identifier__icontains=q)
        )
    exp_resp = _maybe_grid_export(
        request, all_assets, ["id", "asset_type", "title", "category__name", "status__name", "quantity", "amount"], "ressourcen"
    )
    if exp_resp is not None:
        return exp_resp
    contracts = all_assets.filter(asset_type="contract")
    inventory = all_assets.filter(asset_type__in=["inventory", "resource"])
    accounts = all_assets.filter(asset_type="account")
    if mod_map.get("documents", {}).get("can_read"):
        asset_docs = Document.objects.filter(
            Q(topic__in=["asset", "contract", "inventory", "account"]) | Q(asset__isnull=False)
        ).select_related("category", "status", "asset", "person", "unit")
    else:
        asset_docs = Document.objects.none()

    sum_contracts = contracts.aggregate(s=Sum("quantity"))["s"] or Decimal("0.00")
    sum_inventory = inventory.aggregate(s=Sum("quantity"))["s"] or Decimal("0.00")
    sum_accounts = accounts.aggregate(s=Sum("quantity"))["s"] or Decimal("0.00")

    has_finance_kit = False
    all_assets_list = list(all_assets)
    try:
        from django.apps import apps as dj_apps
        if dj_apps.is_installed("finance_kit"):
            from finance_kit.services import get_account_balances
            has_finance_kit = True
            bal_map = {r["ref"]: r["balance"] for r in get_account_balances()}
            for a in all_assets_list:
                if a.asset_type == "account":
                    a.live_balance = bal_map.get(f"account:{a.id}")
    except Exception:
        pass

    chart_payload = json.dumps({
        "overview_labels": ["Verträge", "Inventar", "Konten"],
        "overview_counts": [contracts.count(), inventory.count(), accounts.count()],
        "overview_values": [float(sum_contracts), float(sum_inventory), float(sum_accounts)],
        "contract_labels": [c.title for c in contracts[:8]],
        "contract_values": [float(c.quantity) for c in contracts[:8]],
        "inventory_labels": [i.title for i in inventory[:8]],
        "inventory_values": [float(i.quantity) for i in inventory[:8]],
        "account_labels": [a.title for a in accounts[:8]],
        "account_values": [float(a.quantity) for a in accounts[:8]],
    })

    return render(
        request,
        "domain_kit/assets.html",
        {
            "active_tab": active_tab,
            "can_write": can_write,
            "all_assets": all_assets_list,
            "has_finance_kit": has_finance_kit,
            "contracts": contracts,
            "inventory": inventory,
            "accounts": accounts,
            "asset_docs": asset_docs,
            "sum_contracts": sum_contracts,
            "sum_inventory": sum_inventory,
            "sum_accounts": sum_accounts,
            "chart_payload": chart_payload,
            "contract_categories": Category.for_purpose("contract", "asset", "general"),
            "inventory_categories": Category.for_purpose("inventory", "asset", "general"),
            "account_categories": Category.for_purpose("account", "asset", "general"),
            "all_asset_categories": Category.for_purpose("contract", "inventory", "account", "asset", "general"),
            "doc_categories": Category.for_purpose("document", "general"),
            "statuses": Status.for_scope("asset", "contract", "inventory", "account"),
            "category_filter": category_filter,
            "status_filter": status_filter,
            "q": q,
            "units": Unit.objects.all(),
            "persons": Person.objects.all(),
            "addresses": Address.objects.all(),
            "mod_map": mod_map,
        },
    )


@login_required
def documents_page_view(request):
    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("documents"):
        messages.warning(request, "Das Modul Dokumente ist in den Einstellungen deaktiviert.")
        return redirect("domain_kit:settings" if (getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)) else "/")
    access = get_module_access(request.user, "documents")
    if access == "none":
        return HttpResponseForbidden("Kein Zugriff auf Modul Dokumente.")
    can_write = access == "write"
    topic_filter = request.GET.get("topic", "all")

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff auf Dokumente verweigert.")
        action = request.POST.get("action", "")
        if action == "create_doc":
            docs = _create_documents_from_request(request, default_topic="general")
            return _doc_ajax_or_redirect(request, docs, "domain_kit:documents", f"{len(docs)} Dokument(e) gespeichert.")
        if action == "update_doc":
            doc = get_object_or_404(Document, pk=request.POST.get("pk"))
            _save_document_from_request(request, doc, default_topic="general")
            return _doc_ajax_or_redirect(request, doc, "domain_kit:documents", "Dokument gespeichert.")
        if action == "delete_doc":
            Document.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Dokument gelöscht.")
            return redirect("domain_kit:documents")
        if action == "purge_all_doc_backups":
            qs_b = DocumentBackup.objects.all()
            if not _can_access_sensitive_person_docs(request.user):
                qs_b = qs_b.exclude(Q(document__topic="person") | Q(document__person__isnull=False))
            deleted_count, _ = qs_b.delete()
            messages.success(request, f"{deleted_count} Dokument-Sicherung(en) bereinigt.")
            return redirect("domain_kit:documents")

    docs = Document.objects.select_related("category", "status", "person", "asset", "unit")
    if not _can_access_sensitive_person_docs(request.user):
        docs = docs.exclude(Q(topic="person") | Q(person__isnull=False))
    if topic_filter in ("person", "asset", "contract", "inventory", "account", "finance", "general"):
        docs = docs.filter(topic=topic_filter)
    category_filter = (request.GET.get("category") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    q = (request.GET.get("q") or "").strip()
    if category_filter.isdigit():
        docs = docs.filter(category_id=int(category_filter))
    if status_filter.isdigit():
        docs = docs.filter(status_id=int(status_filter))
    if q:
        docs = docs.filter(Q(title__icontains=q) | Q(notes__icontains=q) | Q(extracted_text__icontains=q))
    exp_resp = _maybe_grid_export(
        request, docs, ["id", "title", "topic", "category__name", "status__name", "amount", "valid_until", "is_public"], "dokumente"
    )
    if exp_resp is not None:
        return exp_resp

    total_amount = docs.aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
    backups_qs = DocumentBackup.objects.all()
    if not _can_access_sensitive_person_docs(request.user):
        backups_qs = backups_qs.exclude(Q(document__topic="person") | Q(document__person__isnull=False))
    total_doc_backups = backups_qs.count() if can_write else 0
    return render(
        request,
        "domain_kit/documents.html",
        {
            "can_write": can_write,
            "topic_filter": topic_filter,
            "category_filter": category_filter,
            "status_filter": status_filter,
            "q": q,
            "documents": docs,
            "total_amount": total_amount,
            "total_doc_backups": total_doc_backups,
            "doc_categories": Category.for_purpose("document", "general"),
            "statuses": Status.for_scope("document"),
            "units": Unit.objects.all(),
            "persons": Person.objects.all(),
            "assets": AssetItem.objects.all(),
        },
    )


def _can_access_sensitive_person_docs(user) -> bool:
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    try:
        from design_studio.permissions import user_has_role
        return user_has_role(user, "management") or user_has_role(user, "hr")
    except Exception:
        return False


def _can_access_document(user, doc: Document) -> bool:
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    if get_module_access(user, "documents") == "none":
        return False
    topic = getattr(doc, "topic", "") or ""
    if (topic == "person" or getattr(doc, "person_id", None) is not None) and not _can_access_sensitive_person_docs(user):
        return False
    if topic == "contract":
        return get_module_access(user, "contracts") != "none"
    if topic in ("account", "finance"):
        return get_module_access(user, "accounts") != "none"
    return True


def can_edit_document(user, doc: Document) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    return _can_access_document(user, doc) and get_module_access(user, "documents") == "write"


def serialize_document_backups(doc: Document, limit: int = 25) -> list[dict]:
    items = []
    for b in doc.backups.select_related("created_by").all()[:limit]:
        author = ""
        if b.created_by:
            author = b.created_by.get_full_name() or b.created_by.username
        items.append({
            "id": b.id,
            "created_at": timezone.localtime(b.created_at).strftime("%d.%m.%Y %H:%M"),
            "created_by": author,
            "size_bytes": len((b.content or "").encode("utf-8")),
        })
    return items


def save_document_text_content(doc: Document, content: str, user=None, create_backup: bool = True) -> dict:
    if not doc.file:
        raise ValueError("Keine Datei hinterlegt.")
    fname = doc.file_name or doc.file.name.rsplit("/", 1)[-1]
    if not is_editable_text_filename(fname):
        raise ValueError("Dieses Dateiformat kann nicht direkt bearbeitet werden.")
    encoded = (content or "").encode("utf-8")
    if len(encoded) > MAX_EDIT_BYTES:
        raise ValueError(f"Datei ist zu groß für die direkte Bearbeitung (max. {MAX_EDIT_BYTES // 1024} KB).")

    old_content = ""
    try:
        with doc.file.open("rb") as fobj:
            old_content = read_editable_text(fobj)
    except Exception:
        old_content = ""

    if create_backup and old_content != content:
        DocumentBackup.objects.create(
            document=doc,
            file_name=fname,
            content=old_content,
            created_by=user if (user and getattr(user, "is_authenticated", False)) else None,
        )

    try:
        doc.file.close()
    except Exception:
        pass

    storage = doc.file.storage
    existing_name = doc.file.name
    if existing_name:
        try:
            if storage.exists(existing_name):
                storage.delete(existing_name)
            saved_name = storage.save(existing_name, ContentFile(encoded))
            doc.file.name = saved_name
        except PermissionError:
            saved_name = storage.save(existing_name, ContentFile(encoded))
            doc.file.name = saved_name
    else:
        doc.file.save(fname, ContentFile(encoded), save=False)

    with doc.file.open("rb") as fobj:
        doc.extracted_text = extract_text_from_file(fobj, filename=fname)
        res = render_document_preview(fobj, filename=fname, fallback_text=doc.extracted_text or "")

    doc.save(update_fields=["file", "extracted_text"])
    return {
        **res,
        "raw_content": content,
        "backups": serialize_document_backups(doc),
    }


def handle_document_edit_action(request, doc: Document) -> JsonResponse:
    if not can_edit_document(request.user, doc):
        return JsonResponse({"status": "error", "message": "Kein Schreibzugriff auf dieses Dokument."}, status=403)
    if not doc.file:
        return JsonResponse({"status": "error", "message": "Keine Datei hinterlegt."}, status=400)
    fname = doc.file_name or doc.file.name.rsplit("/", 1)[-1]
    if not is_editable_text_filename(fname):
        return JsonResponse({"status": "error", "message": "Dieses Dateiformat kann nicht direkt bearbeitet werden."}, status=400)

    payload = {}
    if request.content_type and "application/json" in request.content_type:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"status": "error", "message": "Ungültiges JSON."}, status=400)
    else:
        payload = request.POST

    action = (payload.get("action") or "save").strip()
    try:
        if action == "save":
            if "content" not in payload:
                return JsonResponse({"status": "error", "message": "Kein Inhalt übermittelt."}, status=400)
            res = save_document_text_content(doc, str(payload.get("content", "")), user=request.user, create_backup=True)
            return JsonResponse({"status": "ok", "title": doc.title, "filename": fname, "can_edit": True, **res})
        if action == "restore":
            backup_id = _to_int(payload.get("backup_id"), 0)
            backup = doc.backups.filter(pk=backup_id).first()
            if not backup:
                return JsonResponse({"status": "error", "message": "Sicherheitskopie nicht gefunden."}, status=404)
            res = save_document_text_content(doc, backup.content, user=request.user, create_backup=True)
            return JsonResponse({"status": "ok", "title": doc.title, "filename": fname, "can_edit": True, "restored_id": backup.id, **res})
        if action == "delete_backup":
            backup_id = _to_int(payload.get("backup_id"), 0)
            deleted, _ = doc.backups.filter(pk=backup_id).delete()
            return JsonResponse({"status": "ok", "deleted": deleted, "backups": serialize_document_backups(doc)})
        if action == "purge_backups":
            deleted, _ = doc.backups.all().delete()
            return JsonResponse({"status": "ok", "deleted": deleted, "backups": []})
        return JsonResponse({"status": "error", "message": "Unbekannte Aktion."}, status=400)
    except ValueError as exc:
        return JsonResponse({"status": "error", "message": str(exc)}, status=400)


def person_photo_view(request, pk):
    person = get_object_or_404(Person, pk=pk)
    if not person.is_public:
        if not request.user.is_authenticated:
            return HttpResponseForbidden("Anmeldung erforderlich.")
        if get_module_access(request.user, "persons") == "none":
            return HttpResponseForbidden("Kein Zugriff auf Personen.")
    if not person.photo:
        raise Http404("Kein Bild hinterlegt.")
    ctype, _ = mimetypes.guess_type(person.photo.name)
    is_safe_img = (ctype or "").lower() in ("image/png", "image/jpeg", "image/gif", "image/webp")
    resp = FileResponse(person.photo.open("rb"), as_attachment=not is_safe_img, content_type=ctype or "application/octet-stream")
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@login_required
@xframe_options_sameorigin
def view_document_view(request, pk):
    doc = get_object_or_404(Document, pk=pk)
    if not _can_access_document(request.user, doc):
        return HttpResponseForbidden("Kein Zugriff auf Dokumente.")
    if not doc.file:
        raise Http404("Keine Datei hinterlegt.")
    fname = doc.file_name or doc.file.name.rsplit("/", 1)[-1]
    ctype, _ = mimetypes.guess_type(fname)
    ctype_l = (ctype or "").lower()
    is_safe_inline = ctype_l in ("application/pdf", "text/plain", "image/png", "image/jpeg", "image/gif", "image/webp")
    resp = FileResponse(doc.file.open("rb"), as_attachment=not is_safe_inline, filename=fname, content_type=ctype or "application/octet-stream")
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def get_media_api_list_url() -> str:
    try:
        return reverse("design_studio:media_api_list")
    except Exception:
        return ""


@login_required
@xframe_options_sameorigin
def preview_document_view(request, pk):
    doc = get_object_or_404(Document, pk=pk)
    if not _can_access_document(request.user, doc):
        return HttpResponseForbidden("Kein Zugriff auf Dokumente.")
    fname = doc.file_name or (doc.file.name.rsplit("/", 1)[-1] if doc.file else doc.title)
    editable = bool(doc.file and is_editable_text_filename(fname) and can_edit_document(request.user, doc))
    raw_content = ""
    fobj = doc.file.open("rb") if doc.file else None
    try:
        res = render_document_preview(fobj, filename=fname, fallback_text=doc.extracted_text or "")
        if editable and fobj:
            raw_content = read_editable_text(fobj)
    finally:
        if fobj:
            fobj.close()
    payload = {"status": "ok", "title": doc.title, "filename": fname, "can_edit": editable, **res}
    if editable:
        payload["edit_url"] = reverse("domain_kit:document_edit_content", args=[doc.id])
        payload["raw_content"] = raw_content
        payload["backups"] = serialize_document_backups(doc)
        payload["media_api_url"] = get_media_api_list_url()
    return JsonResponse(payload)


@login_required
@require_POST
def edit_document_content_view(request, pk):
    doc = get_object_or_404(Document, pk=pk)
    return handle_document_edit_action(request, doc)


@login_required
def download_document_view(request, pk):
    doc = get_object_or_404(Document, pk=pk)
    if not _can_access_document(request.user, doc):
        return HttpResponseForbidden("Kein Zugriff auf Dokumente.")
    if not doc.file:
        raise Http404("Keine Datei hinterlegt.")
    resp = FileResponse(doc.file.open("rb"), as_attachment=True, filename=doc.file_name or doc.file.name.rsplit("/", 1)[-1])
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@login_required
def global_search_view(request):
    from .search_engine import run_global_search

    solo = DomainModuleSettings.get_solo()
    if not solo.is_module_enabled("global_search"):
        messages.warning(request, "Die Globale Suche ist in den Einstellungen deaktiviert.")
        return redirect("domain_kit:settings" if (getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)) else "/")

    if not (getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False)):
        group_ids = list(request.user.groups.values_list("id", flat=True))
        if group_ids:
            explicit_perms = list(
                DomainGroupPermission.objects.filter(
                    group_id__in=group_ids, module_key="global_search"
                ).values_list("access_level", flat=True)
            )
            if explicit_perms and all(lvl == "none" for lvl in explicit_perms):
                return HttpResponseForbidden("Kein Zugriff auf Globale Suche.")

    q = (request.GET.get("q") or "").strip()
    scope_filter = (request.GET.get("scope") or "").strip()
    res = run_global_search(request, q, scope_filter=scope_filter)
    legacy = res["legacy"]

    return render(
        request,
        "domain_kit/search.html",
        {
            "q": q,
            "scope_filter": scope_filter,
            "total_hits": res["total_hits"],
            "visible_hits": res["visible_hits"],
            "search_scopes": res["scopes"],
            "search_all_groups": res["all_groups"],
            "search_groups": res["groups"],
            "found_persons": legacy["found_persons"],
            "found_addresses": legacy["found_addresses"],
            "found_assets": legacy["found_assets"],
            "found_documents": legacy["found_documents"],
            "found_categories": legacy["found_categories"],
        },
    )


@login_required
def settings_page_view(request):
    access = get_module_access(request.user, "master_data")
    is_admin = bool(getattr(request.user, "is_staff", False) or getattr(request.user, "is_superuser", False))
    if access == "none" and not is_admin:
        return HttpResponseForbidden("Kein Zugriff auf Stammdaten & Schaltzentrale.")
    can_write = is_admin or (access == "write")
    active_tab = request.GET.get("tab", "modules" if is_admin else "categories")
    solo = DomainModuleSettings.get_solo()

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        action = request.POST.get("action", "")

        if action == "save_modules" and is_admin:
            if request.POST.get("apply_profile"):
                p = request.POST.get("apply_profile")
                solo.apply_profile(p)
                profile_names = {
                    "all": "Vollständig",
                    "persons": "Nur Personen & Kontakte",
                    "documents": "Nur Dokumente",
                    "assets": "Nur Assets & Inventar",
                    "master_data": "Nur Stammdaten",
                }
                messages.success(request, f"Profil '{profile_names.get(p, p)}' erfolgreich angewendet.")
                return redirect(f"{request.path}?tab=modules")

            for mod_key, _ in MODULE_CHOICES:
                setattr(solo, f"enable_{mod_key}", bool(request.POST.get(f"enable_{mod_key}")))
            solo.save()
            for grp in Group.objects.all():
                for mod_key, _ in MODULE_CHOICES:
                    lvl = request.POST.get(f"perm_{grp.id}_{mod_key}")
                    if lvl in ("none", "read", "write"):
                        DomainGroupPermission.objects.update_or_create(
                            group=grp,
                            module_key=mod_key,
                            defaults={"access_level": lvl},
                        )
            messages.success(request, "Modul-Schaltzentrale & Gruppenrechte gespeichert.")
            return redirect(f"{request.path}?tab=modules")

        if action == "seed_defaults" and is_admin:
            stats = seed_domain_defaults()
            messages.success(request, f"Standard-Stammdaten & Gruppen geladen ({stats}).")
            return redirect(f"{request.path}?tab=modules")

        if action == "purge_module":
            if not getattr(request.user, "is_superuser", False):
                return HttpResponseForbidden("Nur Superuser/Admin darf Modul-Daten bereinigen.")
            mod_key = request.POST.get("module_key", "")
            if request.POST.get("confirm_purge") != mod_key:
                messages.error(request, "Löschung abgebrochen: Bestätigung fehlte.")
                return redirect(f"{request.path}?tab=modules")
            deleted = purge_module_data(mod_key)
            messages.warning(request, f"Modul '{mod_key}' bereinigt ({deleted} Datensätze gelöscht).")
            return redirect(f"{request.path}?tab=modules")

        if action == "create_group" and is_admin:
            gname = (request.POST.get("group_name") or "").strip()[:150]
            if gname:
                Group.objects.get_or_create(name=gname)
                messages.success(request, f"Django-Gruppe '{gname}' angelegt.")
            return redirect(f"{request.path}?tab=modules")

        if action in ("create_category", "update_category"):
            cat = get_object_or_404(Category, pk=request.POST.get("pk")) if action == "update_category" else Category()
            cat.name = (request.POST.get("name") or "Kategorie").strip()[:100]
            cat.purpose = request.POST.get("purpose") if request.POST.get("purpose") in dict(PURPOSE_CHOICES) else "general"
            cat.code = (request.POST.get("code") or "").strip()[:40]
            cat.value = (request.POST.get("value") or "").strip()[:80]
            cat.color_state = max(1, min(8, _to_int(request.POST.get("color_state"), 1)))
            cat.custom_color = (request.POST.get("custom_color") or "").strip()[:16] if request.POST.get("use_custom_color") else ""
            cat.position = _to_int(request.POST.get("position"), 10)
            cat.save()
            messages.success(request, "Kategorie gespeichert.")
            ret_purpose = (request.POST.get("return_purpose") or "").strip()
            return redirect(f"{request.path}?tab=categories" + (f"&purpose={ret_purpose}" if ret_purpose else ""))

        if action == "delete_category":
            Category.objects.filter(pk=request.POST.get("pk")).delete()
            ret_purpose = (request.POST.get("return_purpose") or "").strip()
            return redirect(f"{request.path}?tab=categories" + (f"&purpose={ret_purpose}" if ret_purpose else ""))

        if action in ("create_unit", "update_unit"):
            u = get_object_or_404(Unit, pk=request.POST.get("pk")) if action == "update_unit" else Unit()
            u.name = (request.POST.get("name") or "Einheit").strip()[:60]
            u.symbol = (request.POST.get("symbol") or "Stk.").strip()[:20]
            dim = (request.POST.get("dimension") or "count").strip()[:24]
            u.dimension = dim if dim in dict(Unit.DIMENSION_CHOICES) else "other"
            u.decimals = max(0, min(6, _to_int(request.POST.get("decimals"), 2)))
            u.position = _to_int(request.POST.get("position"), 10)
            u.save()
            messages.success(request, "Maßeinheit gespeichert.")
            return redirect(f"{request.path}?tab=units")

        if action == "delete_unit":
            Unit.objects.filter(pk=request.POST.get("pk")).delete()
            return redirect(f"{request.path}?tab=units")

        if action in ("create_status", "update_status"):
            st = get_object_or_404(Status, pk=request.POST.get("pk")) if action == "update_status" else Status()
            st.name = (request.POST.get("name") or "Status").strip()[:60]
            st.scope = (request.POST.get("scope") or "global").strip()[:32]
            st.color_state = max(1, min(8, _to_int(request.POST.get("color_state"), 1)))
            st.custom_color = (request.POST.get("custom_color") or "").strip()[:16] if request.POST.get("use_custom_color") else ""
            st.position = _to_int(request.POST.get("position"), 10)
            st.is_final = bool(request.POST.get("is_final"))
            st.save()
            messages.success(request, "Status gespeichert.")
            ret_scope = (request.POST.get("return_scope") or "").strip()
            return redirect(f"{request.path}?tab=statuses" + (f"&scope={ret_scope}" if ret_scope else ""))

        if action == "delete_status":
            Status.objects.filter(pk=request.POST.get("pk")).delete()
            ret_scope = (request.POST.get("return_scope") or "").strip()
            return redirect(f"{request.path}?tab=statuses" + (f"&scope={ret_scope}" if ret_scope else ""))

        if action in ("create_role", "update_role"):
            rl = get_object_or_404(Role, pk=request.POST.get("pk")) if action == "update_role" else Role()
            rl.name = (request.POST.get("name") or "Rolle").strip()[:80]
            rl.category = _fk_or_none(Category, request.POST.get("category_id"))
            rl.color_state = max(1, min(8, _to_int(request.POST.get("color_state"), 1)))
            rl.custom_color = (request.POST.get("custom_color") or "").strip()[:16] if request.POST.get("use_custom_color") else ""
            rl.position = _to_int(request.POST.get("position"), 10)
            rl.description = (request.POST.get("description") or "").strip()[:200]
            rl.save()
            messages.success(request, "Rolle gespeichert.")
            return redirect(f"{request.path}?tab=roles")

        if action == "delete_role":
            Role.objects.filter(pk=request.POST.get("pk")).delete()
            return redirect(f"{request.path}?tab=roles")

        if action == "apply_glossary_preset":
            from .services import apply_glossary_preset
            preset = (request.POST.get("preset") or "general").strip()
            overwrite = request.POST.get("overwrite") in ("1", "on", "true")
            cnt = apply_glossary_preset(preset, overwrite=overwrite)
            messages.success(request, f"Glossar-Vorlage „{preset}“ angewendet ({cnt} Einträge aktualisiert/angelegt).")
            return redirect(f"{request.path}?tab=glossary")

        if action in ("create_glossary", "update_glossary"):
            from django.utils.text import slugify
            from .models import GLOSSARY_AUDIENCE_CHOICES, GLOSSARY_SCOPE_CHOICES, GlossaryTerm
            valid_scopes = {k for k, _ in GLOSSARY_SCOPE_CHOICES}
            valid_audiences = {k for k, _ in GLOSSARY_AUDIENCE_CHOICES}
            if action == "update_glossary":
                gt = get_object_or_404(GlossaryTerm, pk=request.POST.get("pk"))
            else:
                raw_key = slugify(request.POST.get("key") or request.POST.get("label") or "")[:64]
                if not raw_key:
                    messages.error(request, "Bitte einen gültigen Schlüssel oder Begriff angeben.")
                    return redirect(f"{request.path}?tab=glossary")
                gt, _ = GlossaryTerm.objects.get_or_create(key=raw_key, defaults={"label": raw_key})
            gt.label = (request.POST.get("label") or gt.key).strip()[:80]
            gt.plural_label = (request.POST.get("plural_label") or "").strip()[:80]
            gt.description = (request.POST.get("description") or "").strip()[:1000]
            sc = (request.POST.get("scope") or "general").strip()
            gt.scope = sc if sc in valid_scopes else "general"
            aud = (request.POST.get("help_audience") or "all").strip()
            gt.help_audience = aud if aud in valid_audiences else "all"
            gt.position = _to_int(request.POST.get("position"), 10)
            gt.show_in_help = bool(request.POST.get("show_in_help"))
            gt.save()
            messages.success(request, f"Begriff „{gt.label}“ gespeichert.")
            return redirect(f"{request.path}?tab=glossary")

        if action == "delete_glossary":
            from .models import GlossaryTerm
            GlossaryTerm.objects.filter(pk=request.POST.get("pk")).delete()
            messages.success(request, "Glossar-Eintrag entfernt.")
            return redirect(f"{request.path}?tab=glossary")

    ensure_group_permission_rows()
    groups = list(Group.objects.all().order_by("name"))
    perm_lookup = {
        (p.group_id, p.module_key): p.access_level
        for p in DomainGroupPermission.objects.all()
    }
    module_rows = []
    for mod_key, mod_label in MODULE_CHOICES:
        module_rows.append({
            "key": mod_key,
            "label": mod_label,
            "enabled": solo.is_module_enabled(mod_key),
            "record_count": count_module_data(mod_key),
            "group_perms": [
                {"group": g, "level": perm_lookup.get((g.id, mod_key), "none")}
                for g in groups
            ],
        })

    purpose_filter = request.GET.get("purpose", "")
    cat_q = (request.GET.get("q") or "").strip()
    cats_qs = Category.objects.all()
    if purpose_filter:
        cats_qs = cats_qs.filter(purpose=purpose_filter)
    if cat_q:
        cats_qs = cats_qs.filter(Q(name__icontains=cat_q) | Q(code__icontains=cat_q) | Q(value__icontains=cat_q))
    state_labels = {}
    try:
        from design_studio.engine import STATES as DS_STATES
        state_labels = {int(st["index"]): str(st["n"]) for st in DS_STATES}
    except Exception:
        pass
    cats = list(cats_qs)
    for c in cats:
        c.color_label = state_labels.get(c.color_state, f"Farbe {c.color_state}")
    scope_filter = request.GET.get("scope", "")
    status_scope_choices = [
        ("global", "Global (überall verfügbar)"),
        ("document", "Dokumente"),
        ("person", "Personen & Adressen"),
        ("contract", "Verträge"),
        ("inventory", "Inventar"),
        ("account", "Konten"),
        ("finance", "Finanzen & Buchhaltung"),
        ("asset", "Assets (Allgemein)"),
    ]
    scope_label_map = dict(status_scope_choices)
    sts = list(Status.objects.filter(scope=scope_filter) if scope_filter else Status.objects.all())
    for s in sts:
        s.scope_label = scope_label_map.get(s.scope, s.scope)
        s.color_label = state_labels.get(s.color_state, f"Farbe {s.color_state}")
    roles_list = list(Role.objects.select_related("category"))
    for rl in roles_list:
        rl.color_label = state_labels.get(rl.color_state, f"Farbe {rl.color_state}")
    state_labels_items = [(str(i), state_labels.get(i, f"Farbe {i}")) for i in range(1, 9)]

    from .models import GLOSSARY_AUDIENCE_CHOICES, GLOSSARY_SCOPE_CHOICES, GlossaryTerm
    from .services import GLOSSARY_PRESET_LABELS

    glossary_scope_filter = (request.GET.get("gscope") or "").strip()
    glossary_qs = GlossaryTerm.objects.all()
    if glossary_scope_filter:
        glossary_qs = glossary_qs.filter(scope=glossary_scope_filter)

    group_rows = []
    for g in groups:
        g_mods = []
        active_cnt = 0
        for mod_key, mod_label in MODULE_CHOICES:
            lvl = perm_lookup.get((g.id, mod_key), "none")
            if lvl and lvl != "none":
                active_cnt += 1
            g_mods.append({
                "key": mod_key,
                "label": mod_label,
                "enabled": solo.is_module_enabled(mod_key),
                "level": lvl,
            })
        group_rows.append({
            "group": g,
            "modules": g_mods,
            "active_count": active_cnt,
        })

    return render(
        request,
        "domain_kit/settings.html",
        {
            "active_tab": active_tab,
            "is_admin": is_admin,
            "can_write": can_write,
            "module_rows": module_rows,
            "group_rows": group_rows,
            "groups": groups,
            "access_choices": ACCESS_CHOICES,
            "purpose_choices": PURPOSE_CHOICES,
            "purpose_filter": purpose_filter,
            "cat_q": cat_q,
            "scope_filter": scope_filter,
            "categories": cats,
            "units": Unit.objects.all(),
            "unit_dimension_choices": Unit.DIMENSION_CHOICES,
            "statuses": sts,
            "status_scope_choices": status_scope_choices,
            "roles": roles_list,
            "role_categories": Category.for_purpose("person", "general"),
            "state_labels_items": state_labels_items,
            "glossary_terms": list(glossary_qs),
            "glossary_scope_choices": GLOSSARY_SCOPE_CHOICES,
            "glossary_audience_choices": GLOSSARY_AUDIENCE_CHOICES,
            "glossary_scope_filter": glossary_scope_filter,
            "glossary_preset_choices": GLOSSARY_PRESET_LABELS,
        },
    )


def get_self_service_person(user, auto_link: bool = True):
    """Return the Person linked to `user` (auto-linking by email if unlinked)."""
    person = (
        Person.objects.filter(user=user)
        .select_related("category", "status")
        .prefetch_related("roles", "addresses")
        .first()
    )
    if person is None and auto_link and getattr(user, "email", ""):
        cand = Person.objects.filter(user__isnull=True, email__iexact=user.email).first()
        if cand is not None:
            cand.user = user
            cand.save(update_fields=["user"])
            person = (
                Person.objects.filter(pk=cand.pk)
                .select_related("category", "status")
                .prefetch_related("roles", "addresses")
                .first()
            )
    return person


def handle_self_service_post(request, person) -> bool:
    """Process contact/address POST actions for a user's linked Person. Returns True if handled."""
    action = (request.POST.get("action") or "").strip()
    if action not in ("save_contact", "create_address", "update_address", "delete_address"):
        return False
    if not person:
        messages.error(request, "Ihrem Benutzerkonto ist noch kein Personenprofil zugeordnet.")
        return True
    if action == "save_contact":
        new_email = (request.POST.get("email") or "").strip()[:140]
        person.email = new_email
        person.phone = (request.POST.get("phone") or "").strip()[:60]
        person.mobile = (request.POST.get("mobile") or "").strip()[:60]
        person.birth_date = request.POST.get("birth_date") or None
        if request.FILES.get("photo"):
            person.photo = request.FILES["photo"]
        elif request.POST.get("remove_photo") == "1":
            person.photo = None
        person.save()
        if new_email and getattr(request.user, "email", "") != new_email:
            request.user.email = new_email
            request.user.save(update_fields=["email"])
        messages.success(request, "Ihre Kontaktdaten wurden aktualisiert.")
        return True
    if action in ("create_address", "update_address"):
        addr = (
            get_object_or_404(Address, pk=request.POST.get("pk"), person=person)
            if action == "update_address"
            else Address(person=person)
        )
        addr.label = (request.POST.get("label") or "Hauptadresse").strip()[:80]
        addr.street = (request.POST.get("street") or "").strip()[:140]
        addr.address_addition = (request.POST.get("address_addition") or "").strip()[:140]
        addr.postal_code = (request.POST.get("postal_code") or "").strip()[:24]
        addr.city = (request.POST.get("city") or "").strip()[:80]
        addr.state = (request.POST.get("state") or "").strip()[:80]
        addr.country = (request.POST.get("country") or "Deutschland").strip()[:60]
        addr.is_primary = bool(request.POST.get("is_primary"))
        addr.save()
        messages.success(request, "Adresse gespeichert.")
        return True
    if action == "delete_address":
        Address.objects.filter(pk=request.POST.get("pk"), person=person).delete()
        messages.success(request, "Adresse entfernt.")
        return True
    return False


@login_required
def self_service_profile_view(request):
    from django.urls import NoReverseMatch, reverse

    person = get_self_service_person(request.user, auto_link=True)
    if request.method == "POST":
        if not request.POST.get("action"):
            post_copy = request.POST.copy()
            post_copy["action"] = "save_contact"
            request.POST = post_copy
        handle_self_service_post(request, person)
        try:
            return redirect(reverse("auth_kit:profile") + "?tab=contact")
        except NoReverseMatch:
            return redirect("domain_kit:self_service")

    try:
        return redirect(reverse("auth_kit:profile") + "?tab=contact")
    except NoReverseMatch:
        pass

    addresses = list(person.addresses.all()) if person else []
    return render(
        request,
        "domain_kit/self_service.html",
        {
            "person": person,
            "addresses": addresses,
        },
    )
