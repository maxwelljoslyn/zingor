"""Views for the characters app."""

import functools
import json
import logging
from collections import OrderedDict, defaultdict
from decimal import InvalidOperation
from fractions import Fraction
from urllib.parse import urldefrag
from urllib.request import Request, urlopen

from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.views import PasswordResetConfirmView
from django.db import transaction
from django.db.models import Q
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.views.decorators.http import require_GET, require_POST

from . import layout, rules
from .bill_of_materials import bill_of_materials, cost_bill, default_market
from .design_document import (
    LAYER_HEIGHT,
    SCHEMA_VERSION,
    SINGULAR,
    check_structure,
    material_specs,
    overlap_problems,
)
from .designs import DesignRejected, commit, save_draft
from .auth_emails import EmailSendError, send_confirmation_email
from .forms import CharacterPictureForm, FeedbackForm, RegistrationForm
from .hoard import HoardError, parse_hoard
from .limits import MAX_PICTURE_MB, MAX_PICTURE_PIXELS
from .models import (
    BonusHitPoints,
    Building,
    Character,
    BuildingMaterial,
    Condition,
    Design,
    DesignDraft,
    HitDie,
    InventionMaintenance,
    Item,
    LayoutOrder,
    Parcel,
    Profile,
    Room,
    SageAbilityPoints,
    SageChosenField,
    SageConcentration,
    SageStudyPoints,
    Spell,
)
from .treasure import split_treasure_by_share
from .units import D, display_magnitude, u

logger = logging.getLogger(__name__)


def character_owner_required(view_func):
    """Reject requests where the logged-in user doesn't own the character.

    Works with views whose URL has a `pk` kwarg pointing to a Character,
    and with views whose URL has an `item_id`, `condition_id`, `hit_die_id`,
    or `spell_id` kwarg pointing to a related object.
    """

    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if "pk" in kwargs:
            char = get_object_or_404(Character, pk=kwargs["pk"])
            owner = char.user
        elif "item_id" in kwargs:
            item = get_object_or_404(Item, pk=kwargs["item_id"])
            owner = item.owner.user
        elif "container_id" in kwargs:
            item = get_object_or_404(Item, pk=kwargs["container_id"])
            owner = item.owner.user
        elif "condition_id" in kwargs:
            cond = get_object_or_404(Condition, pk=kwargs["condition_id"])
            owner = cond.character.user
        elif "hit_die_id" in kwargs:
            hd = get_object_or_404(HitDie, pk=kwargs["hit_die_id"])
            owner = hd.character.user
        elif "bonus_hp_id" in kwargs:
            bonus = get_object_or_404(BonusHitPoints, pk=kwargs["bonus_hp_id"])
            owner = bonus.character.user
        elif "spell_id" in kwargs:
            spell = get_object_or_404(Spell, pk=kwargs["spell_id"])
            owner = spell.character.user
        elif "study_pk" in kwargs:
            row = get_object_or_404(SageStudyPoints, pk=kwargs["study_pk"])
            owner = row.character.user
        else:
            return HttpResponseForbidden("Cannot determine character ownership.")
        if request.user != owner:
            return HttpResponseForbidden("You do not own this character.")
        return view_func(request, *args, **kwargs)

    return wrapper


def staff_required(view_func):
    """Reject requests from anyone but a staff user.

    Zingor has no separate notion of a DM, so `is_staff` is what marks the
    person running the campaign — the tools gated on this one (dividing a
    hoard, so far) act on the whole party rather than on one player's own
    character, which is why character ownership can't be the test.
    """

    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff:
            return HttpResponseForbidden("This page is for the campaign's DM.")
        return view_func(request, *args, **kwargs)

    return wrapper


# --- Helpers ---


def _build_char_data(character):
    """Build the char_data dict from a Character instance for rules.calculate_derived_stats."""
    data = {}
    for ability in Character.ABILITY_NAMES:
        data[ability] = character.current_ability_score(ability)
    # For strength, use effective_strength to handle the 18/percentile boundary
    eff_str, eff_pct = character.current_strength_and_percentile()
    data["strength"] = eff_str
    data["percentile_strength"] = eff_pct
    data["char_class"] = character.char_class
    data["level"] = character.level
    data["thac0"] = character.thac0
    data["xp"] = character.xp
    data["race"] = character.race
    data["sex"] = character.sex
    return data


def _build_ability_data(character, derived, order):
    """Build structured ability data for the template, in the given `order`."""
    ability_data = []
    for ability in order:
        base_score = getattr(character, ability)
        current_score = character.current_ability_score(ability)
        derived_stats = []
        for stat_name, func in rules.abilities.get(ability, {}).items():
            value = derived.get(stat_name)
            derived_stats.append(
                {
                    "label": stat_name,
                    "value": value,
                    "is_modifier": stat_name in rules.SIGNED_STATS,
                    "is_pct": stat_name in rules.PERCENT_STATS,
                }
            )
        entry = {
            "name": ability,
            "field_name": ability,
            "base_score": base_score,
            "current_score": current_score,
            "modifier_total": character.universal_ability_modifier(ability),
            "derived": derived_stats,
        }
        if ability == "strength":
            eff_str, eff_pct = character.current_strength_and_percentile()
            entry["current_score"] = eff_str
            entry["percentile_strength"] = character.percentile_strength
            entry["effective_percentile"] = eff_pct
        ability_data.append(entry)
    return ability_data


def _prefetched_qs(manager, objects):
    """A queryset preloaded with `objects`, mimicking prefetch_related's cache.

    Stored in `_prefetched_objects_cache`, this (rather than a bare list) keeps
    manager semantics intact: `.all()`/iteration are served from `objects` in
    memory, while `.filter()`/`.aggregate()` clone it, drop the result cache, and
    fall through to the database as usual. Setting `_result_cache` without
    iterating means no query is issued to build it.
    """
    qs = manager.all()
    qs._result_cache = list(objects)
    qs._prefetch_related_lookups = ()
    return qs


def _stitch_container_tree(items):
    """Prime each item's contents cache from a flat item list; return top-level.

    The inventory table and `Item.total_weight` recurse through `contents.all()`
    to arbitrary depth. A fixed-depth `prefetch_related` leaves containers nested
    past that depth re-querying one row at a time (the classic N+1). Fetching the
    whole scope in one query and priming `_prefetched_objects_cache["contents"]`
    at every node makes those walks cache-served regardless of nesting depth.

    `items` must already cover every depth in scope (no `container__isnull`
    filter). Returns the roots in input order: the top-level items (`container`
    is null) and, when the scope is not a whole inventory (the items kept at
    one parcel/building, say), those whose container lies outside it.
    """
    items = list(items)
    items_by_id = {item.id: item for item in items}
    children_by_container = defaultdict(list)
    for item in items:
        if item.container_id in items_by_id:
            children_by_container[item.container_id].append(item)
    for item in items:
        # Prime the reverse relation (contents.all() during the recursive walk)
        # and the forward one (item.container, read by the editable row's "Take
        # out" control) so neither issues a per-item query at any depth.
        item._prefetched_objects_cache = {
            "contents": _prefetched_qs(
                item.contents, children_by_container.get(item.id, [])
            )
        }
        if item.container_id in items_by_id:
            item.container = items_by_id[item.container_id]
    return [item for item in items if item.container_id not in items_by_id]


def _sheet_context(character, user):
    """Build the full template context for a character sheet.

    `user` is the viewer, whose per-user layout preferences determine ordering.
    """
    char_data = _build_char_data(character)
    derived = rules.calculate_derived_stats(char_data)
    ability_data = _build_ability_data(
        character, derived, layout.order_for(user, "abilities")
    )
    bodymass_die = character.hit_dice.filter(is_bodymass=True).first()
    level_dice = character.hit_dice.filter(is_bodymass=False)
    # One query for the whole inventory (all depths); stitch the container tree
    # for the item table, then prime the character's inventory cache with the
    # same instances so encumbrance (weight_of_carried_items) reuses them
    # instead of re-querying every container.
    inventory = list(
        character.inventory.select_related(
            "location_parcel", "location_building", "location_room__building"
        )
    )
    items = _stitch_container_tree(inventory)
    if not hasattr(character, "_prefetched_objects_cache"):
        character._prefetched_objects_cache = {}
    character._prefetched_objects_cache["inventory"] = _prefetched_qs(
        character.inventory, inventory
    )
    conditions = character.conditions.all()
    spells = character.spells.all()

    spells_by_level = OrderedDict()
    for spell in spells:
        spells_by_level.setdefault(spell.level, []).append(spell)
    unmemorized_memorize_minutes = sum(
        rules.spell_memorize_minutes(spell.level)
        for spell in spells
        if not spell.is_memorized
    )

    ctx = {
        "character": character,
        "derived": derived,
        "ability_data": ability_data,
        "bodymass_die": bodymass_die,
        "level_dice": level_dice,
        "bonus_hit_points": character.bonus_hit_points.all(),
        "items": items,
        "conditions": conditions,
        "spells_by_level": spells_by_level,
        "unmemorized_memorize_minutes": unmemorized_memorize_minutes,
        "item_weight_units": PINT_UNIT_CHOICES["item_weight"],
        "location_choices": _location_choices(),
        "section_order": layout.section_order(user),
        "notes_blocks": _build_notes_blocks(character, layout.order_for(user, "notes")),
        # Shown next to the picture upload control, so the limits are known
        # before a file is chosen rather than after it has been sent.
        "max_picture_mb": MAX_PICTURE_MB,
        "max_picture_pixels": MAX_PICTURE_PIXELS,
    }
    ctx.update(_build_sage_context(character))
    return ctx


# Editable free-text blocks in the Notes section: key -> display label. The key
# is also the Character field name and the layout row key.
NOTES_FIELDS = {
    "background": "Background",
    "appearance": "Appearance",
    "notes": "Notes",
}


def _location_choices() -> list[tuple[str, str]]:
    """Options for an item row's Location control: (key, label) pairs.

    On the character, somewhere unnamed, then every parcel and building in the
    campaign — any parcel/building, not only ones the character owns, since a
    henchman may well leave gear at the master's manor. A building's rooms
    follow it, including rooms its current design no longer draws: an item
    left in one stays there until moved (see Room).
    """
    choices = [(Item.CARRIED, "Carried"), (Item.STASHED, "Stashed elsewhere")]
    for parcel in Parcel.objects.all():
        choices.append((f"parcel-{parcel.pk}", parcel.name))
    for building in Building.objects.select_related("parcel").prefetch_related("rooms"):
        label = building.name
        if building.parcel_id is not None:
            label += f" ({building.parcel.name})"
        choices.append((f"building-{building.pk}", label))
        for room in building.rooms.all():
            choices.append((f"room-{room.pk}", f"{building.name}: {room.name}"))
    return choices


def _location_from_key(key: str):
    """The `where` a Location control's posted key names, for Item.move_to.

    Returns Item.CARRIED, Item.STASHED, a Parcel, a Building or a Room; None for
    a key that names nothing (malformed, or a place deleted since the page loaded).
    """
    if key in (Item.CARRIED, Item.STASHED):
        return key
    kind, _, pk = key.partition("-")
    model = Room if kind == Room.kind else REAL_ESTATE_MODELS.get(kind)
    if model is None or not pk.isdigit():
        return None
    return model.objects.filter(pk=pk).first()


def _build_notes_blocks(character, order):
    """Notes blocks (key, label, field, value) in the viewer's chosen order."""
    return [
        {
            "key": key,
            "label": NOTES_FIELDS[key],
            "field": key,
            "value": getattr(character, key),
        }
        for key in order
    ]


# --- Field type mapping ---

FIELD_TYPES = {
    "name": "text",
    "kind": "select",
    "race": "select",
    "sex": "select",
    "char_class": "select",
    "level": "number",
    "xp": "number",
    "strength": "number",
    "percentile_strength": "number",
    "dexterity": "number",
    "constitution": "number",
    "intelligence": "number",
    "wisdom": "number",
    "charisma": "number",
    "current_hp": "number",
    "armor_class": "number",
    "thac0": "number",
    "height": "text",
    "weight": "text",
    "notes": "textarea",
    "background": "textarea",
    "appearance": "textarea",
    "encumbrance_multiplier": "text",
}

FIELD_CHOICES = {
    "kind": [value for value, _ in Character.KIND_CHOICES],
    "race": list(rules.races.keys()),
    "sex": ["male", "female"],
    "char_class": list(rules.classes.keys()),
}

INTEGER_FIELDS = {
    "level",
    "xp",
    "strength",
    "percentile_strength",
    "dexterity",
    "constitution",
    "intelligence",
    "wisdom",
    "charisma",
    "current_hp",
    "armor_class",
    "thac0",
}

PINT_FIELDS = {"height", "weight"}

# Short display labels for money pint units (canonical name -> short form)
PINT_UNIT_DISPLAY = {
    "gold_piece": "gp",
    "silver_piece": "sp",
    "copper_piece": "cp",
}

# Valid units offered as a dropdown for each split Pint field.
# Each entry is (canonical pint unit name, short display label). The first
# entry is used as the default when the field has no value yet.
PINT_UNIT_CHOICES = {
    "weight": [("pound", "lb"), ("ounce", "oz")],
    # Item weights (unlike a character's body weight) may also be given in
    # pennyweight: gems, jewellery and other small treasure are weighed in dwt.
    "item_weight": [("pound", "lb"), ("ounce", "oz"), ("pennyweight", "dwt")],
    "capacity": [
        ("gallon", "gal"),
        ("quart", "qt"),
        ("pint", "pt"),
        ("fluid_ounce", "fl oz"),
        ("cubic_foot", "cu ft"),
        ("pound", "lb"),
        ("ounce", "oz"),
        ("item", "items"),
    ],
}

SECTION_FOR_FIELD = {
    "name": "identity",
    "kind": "identity",
    "race": "identity",
    "sex": "identity",
    "char_class": "identity",
    "level": "identity",
    "xp": "identity",
    "height": "identity",
    "weight": "identity",
    "strength": "abilities",
    "percentile_strength": "abilities",
    "dexterity": "abilities",
    "constitution": "abilities",
    "intelligence": "abilities",
    "wisdom": "abilities",
    "charisma": "abilities",
    "current_hp": "hp",
    "armor_class": "abilities",
    "thac0": "abilities",
    "notes": "notes",
    "background": "notes",
    "appearance": "notes",
    "encumbrance_multiplier": "inventory",
}
CONDITION_EDITABLE_FIELDS = {"modifier_type", "target", "value", "source", "scope"}
# When a datum's field changes, which OTHER sheet sections show derived values that
# must refresh out-of-band. Keyed by model, then field name. A field's own primary
# section may be listed harmlessly (_render_section filters it out).
# Deliberately NOT here: value-conditional deps such as "an item that is currency also
# touches identity" — that predicate stays inline in update_item_field.
SECTION_DEPENDENCIES = {
    "character": {
        "strength": ["abilities", "inventory"],
        "percentile_strength": ["abilities", "inventory"],
        # Class and level decide whether THAC0 is looked up or recorded by hand.
        "char_class": ["abilities"],
        "level": ["abilities"],
        "weight": ["inventory"],
        "encumbrance_multiplier": ["inventory"],
    },
    "condition": {
        field: ["abilities", "inventory"] for field in CONDITION_EDITABLE_FIELDS
    },
    # Fields that change an item's carried weight invalidate the encumbrance-derived
    # action-point stats shown in the abilities section (the inventory encumbrance
    # header is refreshed separately, in update_item_field).
    "item": {
        field: ["abilities"] for field in ("weight", "quantity", "location", "is_worn")
    },
}


def dependent_sections(model_key: str, field_name: str) -> list[str]:
    """Sections whose derived values a change to model_key.field_name invalidates."""
    return SECTION_DEPENDENCIES.get(model_key, {}).get(field_name, [])


# --- Auth views ---


class ConfirmingPasswordResetConfirmView(PasswordResetConfirmView):
    """Django's reset-confirm view, but it also marks the email confirmed.

    Completing a password reset proves control of the account's email address —
    the same proof account confirmation requires — so anyone who finishes a reset
    should never then be bounced by the unconfirmed-login gate. Without this, a
    user who forgot their password *and* never confirmed would reset it and still
    be unable to log in.
    """

    success_url = reverse_lazy("characters:password_reset_complete")

    def form_valid(self, form):
        response = super().form_valid(form)
        profile, _ = Profile.objects.get_or_create(user=form.user)
        if not profile.email_confirmed:
            profile.email_confirmed = True
            profile.save(update_fields=["email_confirmed"])
        return response


def register(request):
    if not django_settings.REGISTRATION_ENABLED:
        messages.info(request, "New account registration is currently closed.")
        return redirect("characters:login")
    if request.method == "POST":
        form = RegistrationForm(request.POST)
        if form.is_valid():
            user = form.save()
            Profile.objects.create(user=user, email_confirmed=False)
            try:
                send_confirmation_email(user, request)
            except EmailSendError:
                login(request, user)
                messages.error(
                    request,
                    "Account created, but we couldn't send a confirmation email."
                    " You can resend it from your profile.",
                )
                return redirect("characters:email_confirmation_status")
            if not django_settings.EMAIL_CONFIRMATION_REQUIRED:
                login(request, user)
                messages.success(request, "Email auto-confirmed in dev.")
                return redirect("/")
            else:
                return redirect("characters:register_pending")
    else:
        form = RegistrationForm()
    return render(request, "registration/register.html", {"form": form})


def register_pending(request):
    return render(request, "registration/register_pending.html")


def register_confirm(request, uidb64, token):
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user is not None and default_token_generator.check_token(user, token):
        user.profile.email_confirmed = True
        user.profile.save(update_fields=["email_confirmed"])
        login(request, user)
        messages.success(request, "Your email has been confirmed.")
        return redirect("/")
    return render(request, "registration/register_confirm_invalid.html")


@login_required
@require_POST
def resend_confirmation(request):
    try:
        send_confirmation_email(request.user, request)
    except EmailSendError:
        messages.error(
            request, "Could not send confirmation email. Please try again later."
        )
        return redirect("characters:email_confirmation_status")
    if request.user.profile.email_confirmed:
        messages.success(request, "Email auto-confirmed in dev.")
    else:
        messages.success(request, "Confirmation email sent.")
    return redirect("characters:email_confirmation_status")


@login_required
def email_confirmation_status(request):
    if request.method == "POST":
        new_email = request.POST.get("email", "").strip()
        if new_email:
            request.user.email = new_email
            request.user.save(update_fields=["email"])
            messages.success(request, "Email address updated.")
        return redirect("characters:email_confirmation_status")
    return render(request, "registration/email_confirmation_status.html")


# --- User profiles ---


@login_required
def user_profile(request, username: str):
    """Profile page for a user, listing their characters.

    A user may POST a new `display_name` to their own profile; blank
    means "use the username" (see the `display_name` template filter).
    """
    profile_user = get_object_or_404(
        User.objects.select_related("profile"), username=username
    )
    is_self = request.user == profile_user
    if request.method == "POST":
        if not is_self:
            return HttpResponseForbidden("You can only edit your own profile.")
        profile, _ = Profile.objects.get_or_create(user=profile_user)
        profile.display_name = request.POST.get("display_name", "").strip()[:150]
        profile.save(update_fields=["display_name"])
        messages.success(request, "Display name updated.")
        return redirect("characters:user_profile", username=username)
    characters = Character.objects.filter(user=profile_user).order_by("name")
    return render(
        request,
        "characters/user_profile.html",
        {
            "profile_user": profile_user,
            "characters": characters,
            "is_self": is_self,
        },
    )


# --- Character list ---


def _party_inventory_matches(item: Item, query: str) -> bool:
    """Whether an item belongs in the filtered whole-party item table.

    An item's name is the only thing matched on today; further kinds of filter
    (categories, owners) belong here as extra conjuncts (see #27).
    """
    return query.lower() in item.name.lower()


def _party_inventory_context(query: str) -> dict:
    """Rows for the whole-party item table, filtered by `query`.

    Unfiltered, the table is a container tree: a row per top-level item with its
    contents nested beneath it. A search returns a flat list of matching items
    instead, so a match buried three bags deep still gets a row of its own.

    Either way the tree is stitched from the whole unfiltered scope, so a
    container's total weight and fill level stay right even when the contents
    they are computed from are filtered out of view.
    """
    # Dead/retired characters' gear should not clutter the party's item list.
    # Fetch every active owner's items in one query and stitch the container
    # tree in Python (see _stitch_container_tree) so contents.all() is
    # cache-served at any nesting depth instead of an N+1 per container.
    items = list(
        Item.objects.select_related(
            "owner",
            "owner__user",
            "location_parcel",
            "location_building",
            "location_room__building",
        )
        .filter(owner__is_active=True)
        .order_by("owner__name", "name")
    )
    top_level = _stitch_container_tree(items)
    # Matching in Python rather than the database: the whole scope is fetched
    # already to stitch the tree, so a second filtered query buys nothing.
    rows = (
        [item for item in items if _party_inventory_matches(item, query)]
        if query
        else top_level
    )
    return {"all_items": rows, "item_query": query}


@login_required
def party_inventory(request):
    """The whole-party item table alone, for the search box's htmx swap."""
    query = request.GET.get("q", "").strip()
    return render(
        request,
        "characters/partials/party_inventory.html",
        _party_inventory_context(query),
    )


@login_required
def character_list(request):
    base = Character.objects.select_related("user", "user__profile").prefetch_related(
        "hit_dice", "bonus_hit_points"
    )
    active = base.active().order_by("user__username", "name")
    # Split the active roster: primaries and their henchmen are the party proper;
    # followers, hirelings, and pets are the supporting cast (see #85).
    party_kinds = ["primary", "hench"]
    party_characters = list(active.filter(kind__in=party_kinds))
    # Fighter-equivalent level puts every class on one XP scale, which is how the
    # party divides treasure: one share per FEL (see #88).
    for char in party_characters:
        char.fel = rules.fighter_equivalent_level(char.xp)
    party_fel_total = sum(char.fel for char in party_characters if char.fel is not None)
    other_characters = active.exclude(kind__in=party_kinds)
    inactive_characters = base.filter(is_active=False).order_by(
        "user__username", "name"
    )
    return render(
        request,
        "characters/character_list.html",
        {
            "party_characters": party_characters,
            "party_fel_total": party_fel_total,
            "other_characters": other_characters,
            "inactive_characters": inactive_characters,
            # The page loads unfiltered; the search box swaps in party_inventory.
            **_party_inventory_context(""),
        },
    )


@login_required
@require_POST
def character_create(request):
    character = Character.objects.create(user=request.user)
    return redirect(f"/character/{character.pk}/")


# --- Character sheet ---


@login_required
def character_sheet(request, pk):
    character = get_object_or_404(Character, pk=pk)
    ctx = _sheet_context(character, request.user)
    ctx["is_owner"] = character.user == request.user
    return render(request, "characters/character_sheet.html", ctx)


@login_required
@require_GET
def attack_roll(request, pk):
    """Which armour class a total adjusted attack roll hits, for this character.

    Counting backwards down a descending AC track is the part that is hard to do
    under time pressure at the table, so the roll is entered already adjusted and
    the sheet answers with the AC. Nothing is stored and nothing is character-
    specific beyond THAC0, so this is a GET available to any viewer of the sheet.
    An unparseable or blank roll renders an empty result rather than an error:
    the field is being typed into, not submitted.
    """
    character = get_object_or_404(Character, pk=pk)
    raw_roll = request.GET.get("roll", "").strip()
    try:
        roll = int(raw_roll)
    except ValueError:
        roll = None
    ac_hit = None
    thac0, _ = rules.effective_thac0(
        character.char_class, character.level, character.thac0
    )
    if roll is not None and thac0 is not None:
        ac_hit = rules.armor_class_hit(thac0, roll)
    return render(
        request,
        "characters/partials/attack_roll_result.html",
        {"ac_hit": ac_hit},
    )


@login_required
@require_POST
def save_order(request, scope):
    """Persist the viewer's preferred order for an orderable scope.

    `scope` is either "sections" (the section order) or a section key whose rows
    are reorderable (e.g. "abilities", "notes"). Body is a JSON array of keys;
    unknown keys are dropped and the stored order for this (user, scope) is
    rewritten wholesale. Layout is a per-user display preference, so this is
    unrelated to character ownership.
    """
    allowed = layout.valid_keys(scope)
    if allowed is None:
        return HttpResponseBadRequest("Unknown scope")
    try:
        submitted = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return HttpResponseBadRequest("Invalid JSON body")
    if not isinstance(submitted, list):
        return HttpResponseBadRequest("Expected a JSON array of keys")
    allowed_set = set(allowed)
    order = [key for key in submitted if key in allowed_set]
    with transaction.atomic():
        LayoutOrder.objects.filter(user=request.user, scope=scope).delete()
        LayoutOrder.objects.bulk_create(
            [
                LayoutOrder(user=request.user, scope=scope, key=key, position=i)
                for i, key in enumerate(order)
            ]
        )
    return HttpResponse(status=204)


# --- HTMX field editing ---


@login_required
@character_owner_required
def edit_field(request, pk):
    """Return an inline edit form for a single field."""
    character = get_object_or_404(Character, pk=pk)
    field_name = request.GET.get("field", "")
    field_type = FIELD_TYPES.get(field_name, "text")
    current_value = getattr(character, field_name, None)

    # For PintField, show just the string repr
    if field_name in PINT_FIELDS and current_value is not None:
        current_value = str(current_value)

    # For pint fields with a set value, split into magnitude and unit for the edit form.
    is_pint_split = False
    pint_magnitude = None
    pint_unit = None
    pint_unit_display = None
    pint_unit_choices = PINT_UNIT_CHOICES.get(field_name)
    # Height gets its own feet + inches widget (stored as inches on the backend).
    is_height = field_name == "height"
    height_feet = ""
    height_inches = ""
    if is_height:
        if character.height is not None:
            height_feet, height_inches = character._height_to_feet_inches(
                character.height
            )
    elif field_name in PINT_FIELDS:
        if current_value is not None:
            parts = current_value.split(" ", 1)
            pint_magnitude = parts[0]
            pint_unit = parts[1] if len(parts) > 1 else field_name
            pint_unit_display = PINT_UNIT_DISPLAY.get(pint_unit, pint_unit)
            is_pint_split = True
        elif pint_unit_choices:
            pint_magnitude = ""
            pint_unit = pint_unit_choices[0][0]
            pint_unit_display = PINT_UNIT_DISPLAY.get(pint_unit, pint_unit)
            is_pint_split = True

    section = SECTION_FOR_FIELD.get(field_name, "identity")
    ctx = {
        "character_id": pk,
        "field_name": field_name,
        "field_type": field_type,
        "current_value": current_value,
        "choices": FIELD_CHOICES.get(field_name, []),
        "section": section,
        "is_pint_split": is_pint_split,
        "pint_magnitude": pint_magnitude,
        "pint_unit": pint_unit,
        "pint_unit_display": pint_unit_display,
        "pint_unit_choices": pint_unit_choices,
        "is_height": is_height,
        "height_feet": height_feet,
        "height_inches": height_inches,
    }
    return render(request, "characters/partials/edit_field.html", ctx)


@login_required
@character_owner_required
@require_POST
def update_field(request, pk):
    """Generic field updater."""
    character = get_object_or_404(Character, pk=pk)
    field_name = request.POST.get("field_name", "")
    raw_value = request.POST.get("value", "")

    if field_name not in FIELD_TYPES:
        return HttpResponse("Invalid field", status=400)

    old_value = getattr(character, field_name)

    # Type coercion
    if field_name in INTEGER_FIELDS:
        new_value = int(raw_value) if raw_value else None
    elif field_name == "height":
        feet = request.POST.get("feet", "").strip()
        inches = request.POST.get("inches", "").strip()
        if not feet and not inches:
            new_value = None
        else:
            try:
                feet_val = D(feet or "0")
                inches_val = D(inches or "0")
            except InvalidOperation:
                return HttpResponse("Invalid height", status=400)
            if feet_val < 0 or inches_val < 0:
                return HttpResponse("Height cannot be negative", status=400)
            # Excess inches (>= 12) carry into feet via the sum.
            total_inches = feet_val * 12 + inches_val
            new_value = total_inches * u.inch
    elif field_name in PINT_FIELDS:
        if raw_value:
            pint_unit = request.POST.get("pint_unit", "")
            if pint_unit:
                raw_value = f"{raw_value} {pint_unit}"
            q = u(raw_value)
            new_value = D(q.magnitude) * q.units
        else:
            new_value = None
    elif field_name == "encumbrance_multiplier":
        new_value = D(raw_value) if raw_value else D("1.0")
    elif field_name == "kind":
        # kind is a required categorization; ignore the blank "—" option rather
        # than nulling a non-nullable field.
        valid = {value for value, _ in Character.KIND_CHOICES}
        new_value = raw_value if raw_value in valid else old_value
    else:
        new_value = raw_value if raw_value else None

    setattr(character, field_name, new_value)
    character.save(update_fields=[field_name, "updated_at"])

    # Return the updated section, with OOB updates for cross-section dependencies
    section = SECTION_FOR_FIELD.get(field_name, "identity")
    oob = dependent_sections("character", field_name)
    return _render_section(request, character, section, oob_sections=oob or None)


def _render_section(request, character, section, oob_sections=None, extra_context=None):
    """Render a single section partial, optionally with out-of-band updates.

    oob_sections: list of additional section names to include as hx-swap-oob.
    extra_context: extra template values (e.g. a `notice`) merged into the
    section context.
    """
    ctx = _sheet_context(character, request.user)
    ctx["is_owner"] = character.user == request.user
    if extra_context:
        ctx = {**ctx, **extra_context}
    template_name = f"characters/partials/{section}.html"
    response = render(request, template_name, ctx)

    if oob_sections:
        primary_html = response.content.decode()
        oob_parts = [
            _oob_section_html(request, ctx, oob_section)
            for oob_section in oob_sections
            if oob_section != section
        ]
        full_html = primary_html + "\n".join(oob_parts)
        return HttpResponse(full_html)

    return response


def _oob_fragment_html(request, ctx, target_id: str, template_name: str) -> str:
    """Render a partial with hx-swap-oob injected on its outermost element.

    The element carrying id=target_id becomes an out-of-band swap, so the fragment
    can ride along in a response whose primary target is something else.
    """
    html = render(request, template_name, ctx).content.decode()
    return html.replace(
        f'id="{target_id}"',
        f'id="{target_id}" hx-swap-oob="outerHTML"',
        1,
    )


def _oob_section_html(request, ctx, section: str) -> str:
    """Render a section partial as an out-of-band swap of its own section id."""
    return _oob_fragment_html(
        request, ctx, f"section-{section}", f"characters/partials/{section}.html"
    )


# --- Section refresh endpoints ---


@login_required
def section_refresh(request, pk, section):
    character = get_object_or_404(Character, pk=pk)
    return _render_section(request, character, section)


# --- Character picture ---


@login_required
@require_GET
def character_picture(request, pk):
    """Serve a character's uploaded picture.

    Uploads live under MEDIA_ROOT, which no web server routes (Caddy serves only
    /static/*), so the bytes go out through Django. That also keeps the same
    logged-in gate on pictures as on the sheets they belong to.
    """
    character = get_object_or_404(Character, pk=pk)
    if not character.picture:
        raise Http404("This character has no picture.")
    try:
        return FileResponse(character.picture.open("rb"))
    except FileNotFoundError:
        # The row can outlive its file (restored database, manual cleanup);
        # a missing image is a 404, not a server error.
        raise Http404("This character's picture file is missing.")


def _render_portrait(request, character, extra_context=None):
    """Render the rail's picture block, the swap target for picture changes.

    The picture lives outside the sheet's sections, so it re-renders on its own
    rather than through _render_section.
    """
    ctx = {
        "character": character,
        "is_owner": character.user == request.user,
        "max_picture_mb": MAX_PICTURE_MB,
        "max_picture_pixels": MAX_PICTURE_PIXELS,
    }
    if extra_context:
        ctx.update(extra_context)
    return render(request, "characters/partials/portrait.html", ctx)


@login_required
@character_owner_required
@require_POST
def upload_picture(request, pk):
    """Store an uploaded picture for the character, replacing any existing one."""
    character = get_object_or_404(Character, pk=pk)
    previous = character.picture.name
    form = CharacterPictureForm(request.POST, request.FILES, instance=character)
    if not form.is_valid():
        return _render_portrait(
            request,
            character,
            extra_context={
                "notice": " ".join(form.errors["picture"]),
                "notice_level": "danger",
                # Keep the disclosure open so the error lands next to the input.
                "picture_error": True,
            },
        )
    form.save()
    # Saving a new file doesn't remove the old one, and nothing else refers to
    # it, so it would sit in MEDIA_ROOT forever.
    if previous and previous != character.picture.name:
        character.picture.storage.delete(previous)
    return _render_portrait(request, character)


@login_required
@character_owner_required
@require_POST
def delete_picture(request, pk):
    """Drop the character's picture, file and all."""
    character = get_object_or_404(Character, pk=pk)
    if character.picture:
        character.picture.delete(save=False)
        character.save(update_fields=["picture", "updated_at"])
    return _render_portrait(request, character)


# --- Item field editing ---

# Item fields with no cross-section effect: their save swaps just the item's <tr>.
# A bare-row response parses cleanly in table context. Every other field can change
# carried weight or wealth, so it re-renders the whole inventory section (a <div>)
# plus <div> OOB sections — never a <tr> primary mixed with <div> OOB siblings, which
# the HTML parser would foster-parent into the table (htmx table-swap gotcha).
ITEM_ROW_LEVEL_FIELDS = {"name", "capacity"}


def _sage_lists_inventory(character) -> bool:
    """Whether the sage section renders rows derived from the inventory.

    True when any visible study keeps built inventions: its device rows and
    its mark-items picker are both read off the item table, so a view that
    adds, removes, splits, or renames items must re-render the sage section
    out-of-band or those lists go stale. For everyone else the sage section
    never mentions items and the extra render would be waste.
    """
    from .sage import invention_catalogue

    return any(
        invention_catalogue(study) is not None
        for study in character.sage_studies.filter(hidden=False).values_list(
            "study", flat=True
        )
    )


def _item_field_is_row_level(item, field_name) -> bool:
    """Whether editing this field of this item can swap just its <tr>.

    A name edit loses the shortcut when the sage section lists the inventory:
    the name appears there too, and a bare-row response cannot carry the sage
    section out-of-band (a <tr> primary with a <div> OOB sibling is the
    foster-parenting gotcha above), so the edit takes the whole-section path.
    edit_item_field and update_item_field must both use this, so the form's
    target and the response agree.
    """
    if field_name not in ITEM_ROW_LEVEL_FIELDS:
        return False
    return not (field_name == "name" and _sage_lists_inventory(item.owner))


def _item_depth(item) -> int:
    """Nesting depth of an item in the container tree (top-level == 0)."""
    depth = 0
    parent = item.container
    while parent is not None:
        depth += 1
        parent = parent.container
    return depth


def _item_row_html(request, item) -> str:
    """Render one item's table row (no recursion into contents) to an HTML string."""
    ctx = {
        "item": item,
        "is_owner": True,
        "depth": _item_depth(item),
        "collapsible": True,
        "location_choices": _location_choices(),
    }
    return render(
        request, "characters/partials/_item_row_cells.html", ctx
    ).content.decode()


@login_required
@character_owner_required
@require_GET
def item_row(request, item_id):
    """Re-render a single item's row (used to cancel an inline field edit)."""
    item = get_object_or_404(Item, pk=item_id)
    return HttpResponse(_item_row_html(request, item))


@login_required
@character_owner_required
def edit_item_field(request, item_id):
    """Return an inline edit form for a single item field."""
    item = get_object_or_404(Item, pk=item_id)
    field_name = request.GET.get("field", "")

    is_integer = False
    if field_name == "name":
        current_value = item.name
        is_pint_split = False
        pint_magnitude = None
        pint_unit = None
        pint_unit_display = None
    elif field_name == "quantity":
        current_value = item.quantity
        is_pint_split = False
        is_integer = True
        pint_magnitude = None
        pint_unit = None
        pint_unit_display = None
    elif field_name == "weight":
        if item.currency:
            return HttpResponse("Coin weight is fixed by the rules", status=400)
        weight_str = str(item.weight) if item.weight is not None else "0 ounce"
        parts = weight_str.split(" ", 1)
        pint_magnitude = parts[0]
        pint_unit = parts[1] if len(parts) > 1 else "ounce"
        pint_unit_display = PINT_UNIT_DISPLAY.get(pint_unit, pint_unit)
        current_value = weight_str
        is_pint_split = True
    elif field_name == "capacity":
        cap = item.capacity
        default_unit = PINT_UNIT_CHOICES["capacity"][0][0]
        if cap is not None:
            parts = str(cap).split(" ", 1)
            pint_magnitude = parts[0]
            pint_unit = parts[1] if len(parts) > 1 else default_unit
        else:
            pint_magnitude = ""
            pint_unit = default_unit
        pint_unit_display = PINT_UNIT_DISPLAY.get(pint_unit, pint_unit)
        current_value = str(cap) if cap is not None else ""
        is_pint_split = True
    else:
        return HttpResponse("Invalid field", status=400)

    pint_unit_choices = PINT_UNIT_CHOICES.get(
        "item_weight" if field_name == "weight" else field_name
    )
    # A value stored in some other unit (entered before the unit dropdown existed)
    # keeps an option of its own, so opening the editor can't silently convert it.
    if pint_unit_choices and pint_unit not in [c[0] for c in pint_unit_choices]:
        pint_unit_choices = [
            (pint_unit, PINT_UNIT_DISPLAY.get(pint_unit, pint_unit))
        ] + pint_unit_choices

    ctx = {
        "item": item,
        "field_name": field_name,
        "current_value": current_value,
        "is_pint_split": is_pint_split,
        "is_integer": is_integer,
        "pint_magnitude": pint_magnitude,
        "pint_unit": pint_unit,
        "pint_unit_display": pint_unit_display,
        "pint_unit_choices": pint_unit_choices,
        # Row-level fields swap this item's <tr>; the rest re-render the whole section
        # (see update_item_field), so the form must aim Save/Cancel at the right target.
        "row_level": _item_field_is_row_level(item, field_name),
    }
    return render(request, "characters/partials/item_edit_field.html", ctx)


@login_required
@character_owner_required
@require_POST
def update_item_field(request, item_id):
    """Update a single field on an item."""
    item = get_object_or_404(Item, pk=item_id)
    field_name = request.POST.get("field_name", "")
    raw_value = request.POST.get("value", "")

    if field_name == "name":
        item.name = raw_value
    elif field_name == "weight":
        if item.currency:
            return HttpResponse("Coin weight is fixed by the rules", status=400)
        pint_unit = request.POST.get("pint_unit", "")
        full = f"{raw_value} {pint_unit}" if pint_unit else raw_value
        q = u(full)
        item.weight = str(D(q.magnitude) * q.units)
    elif field_name == "is_worn":
        # Wearing an item implies carrying it, so it leaves wherever it was
        # kept; taking it off leaves it carried.
        if raw_value == "on":
            item.move_to(Item.CARRIED)
        item.is_worn = raw_value == "on"
    elif field_name == "location":
        where = _location_from_key(raw_value)
        if where is None:
            return HttpResponse("Unknown location", status=400)
        # A container's contents go where the container goes (see _relocate).
        _relocate(item, where)
    elif field_name == "quantity":
        try:
            quantity = int(raw_value)
        except (TypeError, ValueError):
            return HttpResponse("Quantity must be a whole number", status=400)
        if quantity == 0 and item.currency:
            # Spending the last coin empties the purse: the stack goes away.
            character = item.owner
            item.delete()
            return _render_section(
                request, character, "inventory", oob_sections=["identity"]
            )
        if quantity < 1:
            return HttpResponse("Quantity must be at least 1", status=400)
        if item.is_container and quantity != 1:
            return HttpResponse("Containers cannot stack", status=400)
        item.quantity = quantity
    elif field_name == "is_container":
        if raw_value == "on" and item.quantity != 1:
            return HttpResponse("Stacked items cannot become containers", status=400)
        if raw_value == "on" and item.currency:
            return HttpResponse("Coins cannot hold other items", status=400)
        item.is_container = raw_value == "on"
        if not item.is_container:
            item.contents.update(container=None)
    elif field_name == "capacity":
        if raw_value:
            pint_unit = request.POST.get("pint_unit", "")
            full = f"{raw_value} {pint_unit}" if pint_unit else raw_value
            q = u(full)
            item.capacity = str(D(q.magnitude) * q.units)
        else:
            item.capacity = None
    else:
        return HttpResponse("Invalid field", status=400)

    # Wearing and location each adjust the other's columns, so persist them all.
    if field_name in {"is_worn", "location"}:
        save_fields = Item.LOCATION_FIELDS
    else:
        save_fields = [field_name]
    item.save(update_fields=save_fields)

    character = item.owner
    # Fields with no cross-section effect swap just this item's <tr>. The response
    # is a bare row, so htmx parses it in table context with nothing to foster-parent.
    if _item_field_is_row_level(item, field_name):
        # Render from the freshly primed inventory cache so a container's total-weight
        # walk stays cache-served (see _sheet_context / _stitch_container_tree).
        _sheet_context(character, request.user)
        primed = {it.pk: it for it in character.inventory.all()}
        row_item = primed.get(item.pk, item)
        return HttpResponse(_item_row_html(request, row_item))

    # Everything else can change carried weight or wealth, so it re-renders the whole
    # inventory section (encumbrance header included) plus out-of-band the sections
    # whose derived values it invalidates. Every part is a <div>, so — unlike a <tr>
    # primary with <div> OOB siblings — nothing gets foster-parented into the table.
    oob = list(dependent_sections("item", field_name))
    # A money edit changes the character's wealth, shown in the identity section.
    # This value-conditional dependency stays inline (not in SECTION_DEPENDENCIES).
    if item.currency:
        oob.append("identity")
    # A rename lands here (rather than row-level) exactly when the sage section
    # lists the inventory, and the name shown there must follow.
    if field_name == "name" and _sage_lists_inventory(character):
        oob.append("sage")
    return _render_section(request, character, "inventory", oob_sections=oob or None)


# --- Container operations ---


def _descendants(item):
    """Every item nested inside `item`, at any depth."""
    for content in item.contents.all():
        yield content
        yield from _descendants(content)


def _relocate(item, where) -> None:
    """Move `item` to `where` (see Item.move_to) along with everything in it.

    The contents are saved here; the item itself is left for the caller, which
    may have other columns of its own to persist. A chest left at the manor
    takes its contents with it, and a chest picked up again brings them back.
    """
    item.move_to(where)
    for content in _descendants(item):
        content.move_to(where)
        content.save(update_fields=Item.LOCATION_FIELDS)


def _would_create_cycle(container, item):
    current = container
    while current is not None:
        if current.pk == item.pk:
            return True
        current = current.container
    return False


@login_required
@character_owner_required
@require_POST
def put_in_container(request, container_id):
    container = get_object_or_404(Item, pk=container_id)
    if not container.is_container:
        return HttpResponse("Item is not a container", status=400)
    item_id = request.POST.get("item_id")
    item = get_object_or_404(Item, pk=item_id, owner=container.owner)
    if item.pk == container.pk:
        return HttpResponse("Cannot put item in itself", status=400)
    if _would_create_cycle(container, item):
        return HttpResponse("Cannot create container cycle", status=400)
    item.container = container
    # Whatever goes into the chest is wherever the chest is.
    _relocate(item, container.whereabouts)
    item.save(update_fields=["container"] + Item.LOCATION_FIELDS)
    return _render_section(request, container.owner, "inventory")


@login_required
@character_owner_required
@require_POST
def remove_from_container(request, item_id):
    item = get_object_or_404(Item, pk=item_id)
    item.container = None
    item.save(update_fields=["container"])
    return _render_section(request, item.owner, "inventory")


@login_required
@character_owner_required
def split_item_form(request, item_id):
    """Return the inline count form the Split button reveals."""
    item = get_object_or_404(Item, pk=item_id)
    if item.quantity < 2:
        return HttpResponse("Nothing to split", status=400)
    return render(request, "characters/partials/item_split_form.html", {"item": item})


@login_required
@character_owner_required
@require_POST
def split_item(request, item_id):
    """Split `count` units off a stack into a sibling row.

    The new row keeps the original's container, flags, and currency; the player
    then drags it wherever it should live. Total quantity is conserved, so
    wealth and encumbrance are unchanged.
    """
    item = get_object_or_404(Item, pk=item_id)
    try:
        count = int(request.POST.get("count", ""))
    except (TypeError, ValueError):
        return HttpResponse("Count must be a whole number", status=400)
    if not 1 <= count < item.quantity:
        return HttpResponse("Count must be less than the stack size", status=400)
    item.quantity -= count
    item.save(update_fields=["quantity"])
    Item.objects.create(
        owner=item.owner,
        name=item.name,
        weight=item.weight,
        currency=item.currency,
        container=item.container,
        is_carried=item.is_carried,
        location_parcel=item.location_parcel,
        location_building=item.location_building,
        location_room=item.location_room,
        is_worn=item.is_worn,
        quantity=count,
        props=dict(item.props or {}),
    )
    # The new sibling row belongs in the sage section too, where the sheet has
    # one: as another built device if the stack was marked, else in the picker.
    oob = ["sage"] if _sage_lists_inventory(item.owner) else None
    return _render_section(request, item.owner, "inventory", oob_sections=oob)


# --- Item CRUD ---


@login_required
@character_owner_required
@require_POST
def add_item(request, pk):
    character = get_object_or_404(Character, pk=pk)
    name = request.POST.get("name", "")
    weight_str = request.POST.get("weight", "")
    # The form posts a bare magnitude plus a unit from the dropdown; a weight that
    # already carries its own unit (e.g. "5 lb") is still accepted as-is.
    pint_unit = request.POST.get("pint_unit", "")
    if weight_str and pint_unit:
        weight_str = f"{weight_str} {pint_unit}"
    is_worn = request.POST.get("is_worn") == "on"
    try:
        quantity = max(1, min(100, int(request.POST.get("quantity", 1))))
    except (TypeError, ValueError):
        quantity = 1

    if weight_str:
        try:
            q = u(weight_str)
            weight = D(q.magnitude) * q.units
        except Exception:
            weight = D(0) * u.oz
    else:
        weight = D(0) * u.oz

    Item.objects.create(
        owner=character,
        name=name,
        weight=str(weight),
        is_worn=is_worn,
        quantity=quantity,
    )

    # A new item belongs in the sage section's mark-items picker, where the
    # sheet has one (see _sage_lists_inventory).
    oob = ["sage"] if _sage_lists_inventory(character) else None
    return _render_section(request, character, "inventory", oob_sections=oob)


@login_required
@character_owner_required
@require_POST
def add_money(request, pk):
    """Add coins: top up the loose top-level stack of that currency, or start one."""
    character = get_object_or_404(Character, pk=pk)
    currency = request.POST.get("currency", "")
    currency_names = dict(Item.CURRENCY_CHOICES)
    if currency not in currency_names:
        return HttpResponse("Unknown currency", status=400)
    try:
        quantity = int(request.POST.get("quantity", ""))
    except (TypeError, ValueError):
        return HttpResponse("Quantity must be a whole number", status=400)
    if quantity < 1:
        return HttpResponse("Quantity must be at least 1", status=400)

    stack = character.inventory.filter(
        currency=currency, container__isnull=True, is_carried=True
    ).first()
    if stack is not None:
        stack.quantity += quantity
        stack.save(update_fields=["quantity"])
    else:
        Item.objects.create(
            owner=character,
            name=currency_names[currency],
            weight=None,
            currency=currency,
            quantity=quantity,
        )
    return _render_section(request, character, "inventory", oob_sections=["identity"])


@login_required
@character_owner_required
def delete_item(request, item_id):
    if request.method != "DELETE":
        return HttpResponse(status=405)
    item = get_object_or_404(Item, pk=item_id)
    character = item.owner
    oob = ["identity"] if item.currency else []
    # The sage section loses the item too, where the sheet has one: its device
    # row if it was marked, else its entry in the mark-items picker.
    if _sage_lists_inventory(character):
        oob.append("sage")
    # Deleting a container is losing the container, not its contents: spill them
    # back into the normal inventory first, or the FK cascade would take them too
    # (same rule as unticking Container in update_item_field).
    item.contents.update(container=None)
    item.delete()
    return _render_section(request, character, "inventory", oob_sections=oob or None)


# --- Real estate ---

# URL kind segment -> model. The kind is part of every real estate URL
# (/parcel/3/, /building/5/update/) so one set of views serves both models;
# RealEstateKindConverter in urls.py restricts the segment to these keys.
REAL_ESTATE_MODELS = {"parcel": Parcel, "building": Building}


def _real_estate_or_404(kind: str, pk: int):
    """The parcel or building at `pk`, owners and their players preloaded."""
    model = REAL_ESTATE_MODELS[kind]
    return get_object_or_404(model.objects.prefetch_related("owners__user"), pk=pk)


def real_estate_editor_required(view_func):
    """Reject requests from anyone who plays none of the parcel/building's owners.

    Wraps views whose URL has `kind` and `pk` kwargs naming a parcel or a
    building. It is fetched once here and handed to the view in place of
    those kwargs, so the view need not look it up again.
    """

    @functools.wraps(view_func)
    def wrapper(request, kind, pk, *args, **kwargs):
        real_estate = _real_estate_or_404(kind, pk)
        if not real_estate.can_edit(request.user):
            return HttpResponseForbidden("You do not own this parcel/building.")
        return view_func(request, real_estate, *args, **kwargs)

    return wrapper


def _real_estate_redirect(request, url: str) -> HttpResponse:
    """Send the browser to `url` after a real estate change.

    An htmx request (the confirmed Delete button) would swap a plain redirect's
    target page into the button's spot; the HX-Redirect header makes it a full
    navigation instead.
    """
    if request.headers.get("HX-Request"):
        return HttpResponse(headers={"HX-Redirect": url})
    return redirect(url)


def _owner_choices(exclude=()) -> list[Character]:
    """Characters offered as a new owner: everyone's, minus those already owning."""
    return list(
        Character.objects.select_related("user", "user__profile")
        .exclude(pk__in=[c.pk for c in exclude])
        .order_by("user__username", "name")
    )


@login_required
def real_estate_list(request):
    """Every parcel and building the party has recorded, plus the create forms."""
    parcels = Parcel.objects.prefetch_related("owners__user", "buildings__owners__user")
    buildings = Building.objects.select_related("parcel").prefetch_related(
        "owners__user"
    )
    return render(
        request,
        "characters/real_estate.html",
        {
            "parcels": parcels,
            "buildings": buildings,
            # The first owner of a new parcel/building must be one of the creator's
            # own characters; the whole roster (retired included) is offered, since
            # a dead character's estate is still an estate.
            "my_characters": request.user.characters.order_by("name"),
        },
    )


@login_required
@require_POST
def real_estate_create(request, kind):
    """Record a new parcel/building, owned by one of the creator's characters."""
    name = request.POST.get("name", "").strip()
    if not name:
        messages.error(request, "A name is required.")
        return redirect("characters:real_estate")
    owner = request.user.characters.filter(pk=request.POST.get("owner")).first()
    if owner is None:
        messages.error(request, "Choose one of your own characters as the owner.")
        return redirect("characters:real_estate")
    fields = {"name": name}
    if kind == "building":
        parcel_pk = request.POST.get("parcel", "")
        if parcel_pk:
            fields["parcel"] = get_object_or_404(Parcel, pk=parcel_pk)
    real_estate = REAL_ESTATE_MODELS[kind].objects.create(**fields)
    real_estate.owners.add(owner)
    return redirect("characters:real_estate_detail", kind=kind, pk=real_estate.pk)


@login_required
def real_estate_detail(request, kind, pk):
    """One parcel/building: its owners, notes, and what stands or lies on it."""
    real_estate = _real_estate_or_404(kind, pk)
    can_edit = real_estate.can_edit(request.user)
    owners = list(real_estate.owners.all())
    ctx = {
        "real_estate": real_estate,
        "kind": kind,
        "can_edit": can_edit,
        "building_designer_enabled": django_settings.BUILDING_DESIGNER_ENABLED,
        "owners": owners,
        "owner_choices": _owner_choices(exclude=owners) if can_edit else [],
    }
    if kind == "parcel":
        ctx["buildings"] = real_estate.buildings.prefetch_related("owners__user")
    else:
        ctx["parcels"] = Parcel.objects.all() if can_edit else []
        if django_settings.BUILDING_DESIGNER_ENABLED:
            ctx["designs"] = real_estate.designs.select_related("head__author")
            ctx["versions"] = real_estate.design_versions.select_related("design")
    # Everything kept here, as a container tree: a chest's contents are stored
    # here too (see _relocate), so the roots are the items whose container is
    # not itself among them. A building's rooms are part of the building.
    if kind == "building":
        stored = Item.objects.filter(
            Q(location_building=real_estate) | Q(location_room__building=real_estate)
        )
    else:
        stored = real_estate.stored_items.all()
    stored = list(
        stored.select_related(
            "owner",
            "owner__user",
            "location_parcel",
            "location_building",
            "location_room__building",
        ).order_by("owner__name", "name")
    )
    ctx["stored_items"] = _stitch_container_tree(stored)
    return render(request, "characters/real_estate_detail.html", ctx)


@login_required
@real_estate_editor_required
@require_POST
def real_estate_update(request, real_estate):
    """Change a parcel/building's name and notes, and a building's parcel."""
    name = request.POST.get("name", "").strip()
    if not name:
        messages.error(request, "A name is required.")
        return redirect(
            "characters:real_estate_detail", kind=real_estate.kind, pk=real_estate.pk
        )
    real_estate.name = name
    real_estate.notes = request.POST.get("notes", "").strip()
    fields = ["name", "notes", "updated_at"]
    if real_estate.kind == "building":
        parcel_pk = request.POST.get("parcel", "")
        real_estate.parcel = (
            get_object_or_404(Parcel, pk=parcel_pk) if parcel_pk else None
        )
        fields.append("parcel")
    real_estate.save(update_fields=fields)
    messages.success(request, "Saved.")
    return redirect(
        "characters:real_estate_detail", kind=real_estate.kind, pk=real_estate.pk
    )


@login_required
@real_estate_editor_required
@require_POST
def real_estate_owner_add(request, real_estate):
    """Add a character to the owner set. Any character will do: the party is
    one campaign, and a co-owner may bring in someone else's character."""
    character = get_object_or_404(Character, pk=request.POST.get("character"))
    real_estate.owners.add(character)
    return redirect(
        "characters:real_estate_detail", kind=real_estate.kind, pk=real_estate.pk
    )


@login_required
@real_estate_editor_required
@require_POST
def real_estate_owner_remove(request, real_estate, character_pk):
    """Drop a character from the owner set, never the last one.

    Removing your own last character is allowed: it is how a parcel/building is
    handed over, and the remaining owners can always add you back.
    """
    character = get_object_or_404(real_estate.owners, pk=character_pk)
    if real_estate.owners.count() == 1:
        messages.error(request, "A parcel/building must keep at least one owner.")
    else:
        real_estate.owners.remove(character)
    return redirect(
        "characters:real_estate_detail", kind=real_estate.kind, pk=real_estate.pk
    )


@login_required
@real_estate_editor_required
@require_POST
def real_estate_delete(request, real_estate):
    """Delete a parcel/building. A deleted parcel's buildings are left standing."""
    real_estate.delete()
    return _real_estate_redirect(request, reverse("characters:real_estate"))


# --- Building designs (#197) ---
#
# The editor is one page of vanilla JS talking JSON to these views. Anyone
# logged in may look at a design and its cost; only a player of one of the
# building's owners may save a draft or commit.


def building_designer_required(view_func):
    """404 unless settings.BUILDING_DESIGNER_ENABLED; the editor is unfinished."""

    @functools.wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not django_settings.BUILDING_DESIGNER_ENABLED:
            raise Http404("The building designer is not enabled.")
        return view_func(request, *args, **kwargs)

    return wrapper


def _design_or_404(pk: int, design_pk: int) -> Design:
    """Design `design_pk` of building `pk`, the building's owners preloaded."""
    return get_object_or_404(
        Design.objects.select_related("building", "head__author").prefetch_related(
            "building__owners__user"
        ),
        pk=design_pk,
        building_id=pk,
    )


def design_editor_required(view_func):
    """Refuse, as JSON, anyone who plays none of the design's building's owners.

    Hands the view the Design in place of the `pk` and `design_pk` kwargs.
    """

    @functools.wraps(view_func)
    def wrapper(request, pk, design_pk, *args, **kwargs):
        design = _design_or_404(pk, design_pk)
        if not design.building.can_edit(request.user):
            return JsonResponse(
                {"problems": ["You do not own this building."]}, status=403
            )
        return view_func(request, design, *args, **kwargs)

    return wrapper


def _json_body(request) -> dict:
    """The request's JSON object body, or DesignRejected."""
    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        raise DesignRejected(["the request is not JSON"])
    if not isinstance(body, dict):
        raise DesignRejected(["the request is not a JSON object"])
    return body


def _rejected(exc: DesignRejected) -> JsonResponse:
    return JsonResponse({"problems": exc.problems}, status=400)


def _money(quantity) -> str:
    """A cost for the readout, in gold: "116.4 gp"."""
    return display_magnitude(quantity.to(u.gp).magnitude) + " gp"


def _material_json(material: BuildingMaterial) -> dict:
    def feet(value):
        return None if value is None else float(value)

    return {
        "key": material.key,
        "name": material.name,
        "usage": material.usage,
        "unit": material.unit,
        "unit_label": material.get_unit_display(),
        "thickness": feet(material.nominal_thickness),
        "width": feet(material.nominal_width),
        "height": feet(material.nominal_height),
    }


def _version_json(version) -> dict | None:
    if version is None:
        return None
    return {
        "id": version.pk,
        "parent": version.parent_id,
        "document": version.read_document(),
        "message": version.message,
        "author": version.author.username if version.author_id else None,
        "created_at": version.created_at.isoformat(),
    }


@building_designer_required
@login_required
@real_estate_editor_required
@require_POST
def building_design_create(request, real_estate):
    """Start a named design on a building, from nothing or from one of its versions."""
    name = request.POST.get("name", "").strip()
    detail = redirect(
        "characters:real_estate_detail", kind="building", pk=real_estate.pk
    )
    if not name:
        messages.error(request, "A design needs a name.")
        return detail
    if real_estate.designs.filter(name=name).exists():
        messages.error(request, f"This building already has a design called {name}.")
        return detail
    head = None
    from_version = request.POST.get("from_version", "")
    if from_version:
        head = get_object_or_404(
            real_estate.design_versions,
            pk=from_version if from_version.isdigit() else 0,
        )
    design = Design.objects.create(building=real_estate, name=name, head=head)
    return redirect(
        "characters:building_design_editor", pk=real_estate.pk, design_pk=design.pk
    )


@building_designer_required
@login_required
@require_GET
def building_design_editor(request, pk, design_pk):
    """The plan editor page; the drawing itself is loaded by building-editor.js."""
    design = _design_or_404(pk, design_pk)
    return render(
        request,
        "characters/building_design_editor.html",
        {
            "design": design,
            "building": design.building,
            "can_edit": design.building.can_edit(request.user),
        },
    )


@building_designer_required
@login_required
@require_GET
def building_design_document(request, pk, design_pk):
    """Everything the editor loads: the head version, the viewer's draft, the catalogue."""
    design = _design_or_404(pk, design_pk)
    can_edit = design.building.can_edit(request.user)
    draft = None
    if can_edit:
        found = DesignDraft.objects.filter(design=design, user=request.user).first()
        if found is not None:
            draft = {
                "document": found.read_document(),
                "base_version": found.base_version_id,
                "updated_at": found.updated_at.isoformat(),
            }
    return JsonResponse(
        {
            "design": {"id": design.pk, "name": design.name},
            "building": {"id": design.building_id, "name": design.building.name},
            "can_edit": can_edit,
            "schema_version": SCHEMA_VERSION,
            "layer_height": LAYER_HEIGHT,
            "head": _version_json(design.head),
            "draft": draft,
            "materials": [_material_json(m) for m in BuildingMaterial.objects.all()],
        }
    )


@building_designer_required
@login_required
@require_POST
@design_editor_required
def building_design_draft(request, design):
    """Autosave the player's working copy: `{document, base_version}`."""
    try:
        body = _json_body(request)
        draft = save_draft(
            design, request.user, body.get("document"), body.get("base_version")
        )
    except DesignRejected as exc:
        return _rejected(exc)
    return JsonResponse({"updated_at": draft.updated_at.isoformat()})


@building_designer_required
@login_required
@require_POST
@design_editor_required
def building_design_draft_discard(request, design):
    """Throw away the player's draft, going back to the design's head."""
    DesignDraft.objects.filter(design=design, user=request.user).delete()
    return JsonResponse({})


@building_designer_required
@login_required
@require_POST
@design_editor_required
def building_design_commit(request, design):
    """Commit `{document, parent, message}` as a new version and move the head to it."""
    try:
        body = _json_body(request)
        message = body.get("message") or ""
        if not isinstance(message, str):
            raise DesignRejected(["the message must be text"])
        result = commit(
            design, body.get("document"), body.get("parent"), request.user, message
        )
    except DesignRejected as exc:
        return _rejected(exc)
    return JsonResponse(
        {
            "version": _version_json(result.version),
            "sibling": result.sibling,
            "rooms": {str(old): new for old, new in result.rooms.items()},
        }
    )


@building_designer_required
@login_required
@require_POST
def building_design_bom(request, pk, design_pk):
    """The bill of materials and cost of `{document}`, with anything wrong with it.

    Every sound shape is priced. A shape with a structure problem cannot be
    (the bill's arithmetic needs its numbers and material), so it is listed
    under `broken` instead, to be priced once fixed. Overlaps are reported
    but still priced: they block a commit, not a running total.
    """
    _design_or_404(pk, design_pk)
    try:
        document = _json_body(request).get("document")
    except DesignRejected as exc:
        return _rejected(exc)
    materials = material_specs()
    report = check_structure(document, materials)
    sound = report.sound_document(document)
    found = report.problems + overlap_problems(sound)
    market = default_market()
    costing = cost_bill(bill_of_materials(sound, materials), market)
    lines = []
    for line in costing.lines:
        material = line.material
        # A material counted one by one reads "1", not "1 each".
        each = material.unit == BuildingMaterial.EACH
        unit = "" if each else " " + material.get_unit_display()
        lines.append(
            {
                "material": material.key,
                "name": material.name,
                "quantity": display_magnitude(line.quantity) + unit,
                # How much of the material one trade good covers, and why.
                "sale_unit": "each"
                if each
                else display_magnitude(material.units_per_good) + unit,
                "basis": material.basis,
                "units": display_magnitude(line.goods),
                "good": str(material.good),
                "price": None
                if line.price is None
                else display_magnitude(line.price.listed.magnitude)
                + " "
                + line.price.coin,
                "cost": None if line.cost is None else _money(line.cost),
            }
        )
    names = dict(BuildingMaterial.objects.values_list("key", "name"))
    broken = []
    for (kind, index), shape_problems in sorted(report.broken.items()):
        if kind == "rooms":
            # A room costs nothing, so there is no price to hold back.
            continue
        shape = document[kind][index]
        if isinstance(shape, dict):
            label = f"{SINGULAR[kind]} {shape.get('id')}"
            key = shape.get("product" if kind == "openings" else "material")
        else:
            label, key = f"{kind}[{index}]", None
        name = (
            names.get(key, "Unknown material")
            if isinstance(key, str)
            else "No material"
        )
        broken.append({"shape": label, "name": name, "problems": shape_problems})
    return JsonResponse(
        {
            "problems": found,
            "market": None if market is None else market.name,
            "lines": lines,
            "broken": broken,
            "total": _money(costing.total),
            "total_cp": str(costing.total.magnitude),
            "unpriced": [line.material.name for line in costing.unpriced],
        }
    )


# --- Condition CRUD ---


@login_required
@character_owner_required
@require_POST
def add_condition(request, pk):
    character = get_object_or_404(Character, pk=pk)
    modifier_type = request.POST.get("modifier_type", "ability")
    # Target only applies to ability conditions, and must name one of the six
    # ability scores exactly (see current_ability_score).
    target = request.POST.get("target", "").strip() or None
    if modifier_type != "ability":
        target = None
    elif target is not None:
        valid = {choice for choice, _ in Condition.ABILITY_TARGET_CHOICES}
        if target not in valid:
            return HttpResponse("Invalid target", status=400)
    value = int(request.POST.get("value", 0))
    source = request.POST.get("source", "")
    scope = request.POST.get("scope", "") or None
    # Scope only refines Strength (via the encumbrance context), so a scope on
    # any other target can never apply. Drop it outside that case.
    if target != "strength":
        scope = None

    Condition.objects.create(
        character=character,
        modifier_type=modifier_type,
        target=target,
        value=value,
        source=source,
        scope=scope,
    )
    return _render_section(
        request,
        character,
        "conditions",
        oob_sections=["abilities", "inventory"],
    )


@login_required
@character_owner_required
def delete_condition(request, condition_id):
    if request.method != "DELETE":
        return HttpResponse(status=405)
    condition = get_object_or_404(Condition, pk=condition_id)
    character = condition.character
    condition.delete()
    return _render_section(
        request,
        character,
        "conditions",
        oob_sections=["abilities", "inventory"],
    )


# The Condition fields a user may edit inline, mirroring the add-condition form.
def _condition_row_html(request, condition, is_owner):
    """Render a single condition's display row partial to an HTML string."""
    ctx = {"cond": condition, "character": condition.character, "is_owner": is_owner}
    return render(
        request, "characters/partials/condition_row.html", ctx
    ).content.decode()


@login_required
@character_owner_required
@require_GET
def edit_condition_field(request, condition_id):
    """Return an inline edit form for a single field of a condition."""
    condition = get_object_or_404(Condition, pk=condition_id)
    field_name = request.GET.get("field", "")
    if field_name not in CONDITION_EDITABLE_FIELDS:
        return HttpResponse("Invalid field", status=400)
    current_value = getattr(condition, field_name)
    ctx = {
        "condition": condition,
        "field_name": field_name,
        "current_value": current_value if current_value is not None else "",
        "modifier_type_choices": Condition.MODIFIER_TYPES,
        "scope_choices": Condition.SCOPE_CHOICES,
        "ability_target_choices": Condition.ABILITY_TARGET_CHOICES,
    }
    return render(request, "characters/partials/condition_edit_field.html", ctx)


@login_required
@character_owner_required
def update_condition_field(request, condition_id):
    """Show or update a single field of a condition.

    Renders only the single condition's row (not the whole conditions section)
    so editing one condition never disturbs an in-progress edit on another row
    or the add-condition form. A GET re-renders the display row (used to cancel
    an edit). A POST validates and saves the one field first, then re-renders
    the row and, because a condition feeds derived stats, out-of-band updates
    the abilities and inventory sections.
    """
    condition = get_object_or_404(Condition, pk=condition_id)
    character = condition.character
    is_owner = character.user == request.user

    if request.method != "POST":
        return HttpResponse(_condition_row_html(request, condition, is_owner))

    field_name = request.POST.get("field_name", "")
    if field_name not in CONDITION_EDITABLE_FIELDS:
        return HttpResponse("Invalid field", status=400)
    raw_value = request.POST.get("value", "")
    update_fields = [field_name]

    if field_name == "source":
        source = raw_value.strip()
        if not source:
            return HttpResponse("Source is required", status=400)
        condition.source = source
    elif field_name == "value":
        try:
            condition.value = int(raw_value)
        except (TypeError, ValueError):
            return HttpResponse("Value must be a whole number", status=400)
    elif field_name == "target":
        target = raw_value.strip()
        valid = {choice for choice, _ in Condition.ABILITY_TARGET_CHOICES}
        if target and target not in valid:
            return HttpResponse("Invalid target", status=400)
        condition.target = target or None
        # Scope only refines Strength, so drop an orphaned scope when the target
        # moves off strength.
        if condition.target != "strength" and condition.scope is not None:
            condition.scope = None
            update_fields.append("scope")
    elif field_name == "modifier_type":
        valid = {choice for choice, _ in Condition.MODIFIER_TYPES}
        if raw_value not in valid:
            return HttpResponse("Invalid modifier type", status=400)
        condition.modifier_type = raw_value
    elif field_name == "scope":
        valid = {choice for choice, _ in Condition.SCOPE_CHOICES}
        if raw_value and raw_value not in valid:
            return HttpResponse("Invalid scope", status=400)
        condition.scope = raw_value or None

    condition.save(update_fields=update_fields)

    ctx = _sheet_context(character, request.user)
    ctx["is_owner"] = is_owner
    row_html = _condition_row_html(request, condition, is_owner)
    oob_parts = [
        _oob_section_html(request, ctx, section)
        for section in dependent_sections("condition", field_name)
    ]
    return HttpResponse(row_html + "\n".join(oob_parts))


# --- Hit Die CRUD ---


@login_required
@character_owner_required
@require_POST
def add_hit_die(request, pk):
    character = get_object_or_404(Character, pk=pk)
    is_bodymass = request.POST.get("is_bodymass") == "true"
    die_type = request.POST.get("die_type", "d10")
    roll = int(request.POST.get("roll", 1))

    if is_bodymass:
        level = None
        con_bonus = 0
    else:
        level = int(request.POST.get("level", 1))
        con_bonus = int(request.POST.get("con_bonus", 0))

    HitDie.objects.create(
        character=character,
        level=level,
        die_type=die_type,
        roll=roll,
        con_bonus=con_bonus,
        is_bodymass=is_bodymass,
    )
    return _render_section(request, character, "hp")


@login_required
@character_owner_required
def delete_hit_die(request, hit_die_id):
    if request.method != "DELETE":
        return HttpResponse(status=405)
    hd = get_object_or_404(HitDie, pk=hit_die_id)
    character = hd.character
    hd.delete()
    return _render_section(request, character, "hp")


@login_required
@character_owner_required
@require_POST
def add_bonus_hp(request, pk):
    character = get_object_or_404(Character, pk=pk)
    amount = int(request.POST.get("amount", 0))
    note = request.POST.get("note", "").strip()
    if amount >= 1 and note:
        BonusHitPoints.objects.create(
            character=character,
            amount=amount,
            note=note,
        )
    return _render_section(request, character, "hp")


@login_required
@character_owner_required
def delete_bonus_hp(request, bonus_hp_id):
    if request.method != "DELETE":
        return HttpResponse(status=405)
    bonus = get_object_or_404(BonusHitPoints, pk=bonus_hp_id)
    character = bonus.character
    bonus.delete()
    return _render_section(request, character, "hp")


# --- Spell CRUD ---


@login_required
@character_owner_required
@require_POST
def add_spell(request, pk):
    character = get_object_or_404(Character, pk=pk)
    name = request.POST.get("name", "")
    level = int(request.POST.get("level", 0))

    Spell.objects.create(character=character, name=name, level=level)
    return _render_section(request, character, "spells")


@login_required
@character_owner_required
def delete_spell(request, spell_id):
    if request.method != "DELETE":
        return HttpResponse(status=405)
    spell = get_object_or_404(Spell, pk=spell_id)
    character = spell.character
    spell.delete()
    return _render_section(request, character, "spells")


@login_required
@character_owner_required
def toggle_spell_memorized(request, spell_id: int) -> HttpResponse:
    if request.method != "POST":
        return HttpResponse(status=405)
    spell = get_object_or_404(Spell, pk=spell_id)
    spell.is_memorized = "value" in request.POST
    spell.save(update_fields=["is_memorized"])
    return _render_section(request, spell.character, "spells")


@login_required
@character_owner_required
@require_POST
def memorize_all_spells(request, pk: int) -> HttpResponse:
    """Mark every one of a character's spells as memorized."""
    character = get_object_or_404(Character, pk=pk)
    character.spells.update(is_memorized=True)
    return _render_section(request, character, "spells")


@login_required
@character_owner_required
@require_POST
def toggle_active(request, pk: int) -> HttpResponse:
    """Flip a character's active status (owner only) and re-render the identity section."""
    character = get_object_or_404(Character, pk=pk)
    character.is_active = not character.is_active
    character.save(update_fields=["is_active"])
    return _render_section(request, character, "identity")


@login_required
@character_owner_required
@require_POST
def toggle_wiki_sync(request, pk: int) -> HttpResponse:
    """Flip a character's wiki-sync flag (owner only) and re-render identity.

    Enabling requires a wiki URL to be set; without one there is nothing to
    sync from.
    """
    character = get_object_or_404(Character, pk=pk)
    if not character.sync_from_wiki and not character.wiki_url:
        return HttpResponse("Set a wiki URL before enabling sync", status=400)
    character.sync_from_wiki = not character.sync_from_wiki
    update_fields = ["sync_from_wiki"]
    if not character.sync_from_wiki:
        # Warnings describe a page Zingor is no longer reading, so drop them
        # rather than have them reappear the moment sync is switched back on.
        character.sync_warnings = []
        update_fields.append("sync_warnings")
    character.save(update_fields=update_fields)
    return _render_section(request, character, "identity")


@login_required
@character_owner_required
def wiki_url_edit(request, pk: int) -> HttpResponse:
    """Return the inline form for editing the character's wiki URL (owner only)."""
    character = get_object_or_404(Character, pk=pk)
    return render(
        request, "characters/partials/wiki_url_edit.html", {"character": character}
    )


@login_required
def wiki_url_control(request, pk: int) -> HttpResponse:
    """Render (GET) or save (POST) the toolbar wiki-page control.

    GET restores the resting control (used by the edit form's Cancel). POST
    saves the URL; only the owner may change it.
    """
    character = get_object_or_404(Character, pk=pk)
    is_owner = character.user == request.user
    saved = False
    if request.method == "POST":
        if not is_owner:
            return HttpResponse(status=403)
        raw = urldefrag(request.POST.get("wiki_url", "").strip()).url
        character.wiki_url = raw or None
        character.save(update_fields=["wiki_url", "updated_at"])
        saved = True
    response = render(
        request,
        "characters/partials/wiki_controls.html",
        {"character": character, "is_owner": is_owner},
    )
    if not saved:
        return response
    # The identity section's wiki-sync toggle appears only when a wiki URL is
    # set, so re-render it out-of-band whenever the URL changes.
    ctx = _sheet_context(character, request.user)
    ctx["is_owner"] = is_owner
    return HttpResponse(
        response.content.decode() + _oob_section_html(request, ctx, "identity")
    )


# --- Sage knowledge ---


def _concentration_entry(row, ability_rows) -> dict:
    """Build the concentration half of one study entry's template context.

    Returns empty-ish values for the great majority of studies, which hold their
    points as one pool and have no concentrations at all. For the few that do,
    the sub-rows come from one of two places depending on the study's mode: an
    "ability" study's buckets are standalone sage abilities, which live in
    ability_rows and are shown in the abilities table as well, while a "bucket"
    study's are rows of its own.

    How a sub-row gets its points then depends on the study's points rule. Under
    "allocated" the study's total is divided among the buckets and ``unallocated``
    is what has not been committed yet — shown as a row of its own, since a study
    with points but no bucket chosen is a perfectly ordinary state and needs
    somewhere to say so. Under "mirrored" every bucket holds the study's whole
    total, so nothing is ever left over and the row is dropped.
    """
    from .sage import concentration_spec, rank_for_points

    spec = concentration_spec(row.study)
    if spec is None:
        return {"concentrations": [], "has_concentrations": False}

    if spec.are_abilities:
        sources = sorted(
            (a for a in ability_rows.values() if a.study == row.study),
            key=lambda a: a.ability.lower(),
        )
        entries = [
            {
                "pk": a.pk,
                "name": a.ability,
                "points": a.points,
                "is_ability": True,
                "granted": False,
            }
            for a in sources
        ]
    else:
        entries = [
            {
                "pk": c.pk,
                "name": c.name,
                "points": c.points,
                "is_ability": False,
                "granted": c.granted,
            }
            for c in sorted(
                (c for c in row.concentrations.all() if not c.hidden),
                key=lambda c: (not c.granted, c.name.lower()),
            )
        ]

    mirrored = spec.mirrored
    for entry in entries:
        entry["points"] = spec.display_points(entry["points"], row.points)
        entry["rank"] = rank_for_points(entry["points"])
        # A mirrored bucket has no number of its own, and a block-priced one
        # costs a fixed amount, so neither offers an editable points input.
        entry["fixed_points"] = mirrored or spec.block is not None
        entry["derived"] = False

    for entry in entries:
        entry["placeholder"] = False
    # A study that confers a subject shows its row from the start, waiting to be
    # named. Zingor cannot fill it in — it does not know the character's
    # religion — and creating it on the player's behalf would mean writing rows
    # from a render, so the row exists because the catalogue says it does and
    # becomes real when the player names it.
    if spec.granted_label and not any(entry["granted"] for entry in entries):
        entries.insert(
            0,
            {
                "pk": None,
                "name": spec.granted_label,
                "points": row.points if mirrored else 0,
                "rank": rank_for_points(row.points if mirrored else 0),
                "is_ability": False,
                "granted": True,
                "fixed_points": True,
                "derived": False,
                "placeholder": True,
            },
        )

    chosen = sum(1 for entry in entries if not entry["granted"])
    # A half-rate row is worked out at render time rather than stored: it is a
    # consequence of the subjects the study already holds, not a bucket the
    # player can edit, delete, or put points into. It waits for the study to
    # hold a subject at all, since half of nothing in particular is nothing —
    # which for Law & Policy is from the start, its granted slot standing there
    # from the first point, and for Politics only once an entity is chosen.
    if spec.half_rate_label and entries:
        half = row.points // 2
        entries.append(
            {
                "pk": None,
                "name": spec.half_rate_label,
                "points": half,
                "rank": rank_for_points(half),
                "is_ability": False,
                "granted": False,
                "fixed_points": True,
                "derived": True,
            }
        )

    # What a closed list still has left. Offering a subject the character
    # already holds would only produce a refusal, so the picker drops it. The
    # derived and not-yet-named rows are not subjects anyone holds, so they take
    # nothing off the list.
    taken = {
        entry["name"]
        for entry in entries
        if not entry["derived"] and not entry["placeholder"]
    }
    addable = [choice for choice in spec.choices if choice not in taken]

    can_add = spec.max_chosen is None or chosen < spec.max_chosen
    if spec.closed and not addable:
        can_add = False
    affordable = None
    if spec.block is not None:
        # One subject per block of points, so what the study can afford is
        # arithmetic and the sheet holds the player to it.
        affordable = row.points // spec.block
        can_add = can_add and chosen < affordable

    allocated = (
        0
        if mirrored
        else sum(
            entry["points"]
            for entry in entries
            if not entry["derived"] and not entry["placeholder"]
        )
    )
    return {
        "concentrations": entries,
        "has_concentrations": True,
        "concentration_choices": spec.choices,
        "concentration_closed": spec.closed,
        "concentration_addable": addable,
        "concentration_block": spec.block,
        "concentration_affordable": affordable,
        "concentration_can_add": can_add,
        "concentration_mirrored": mirrored,
        "allocated": allocated,
        "unallocated": None if mirrored else row.points - allocated,
    }


def _maintenance_entry(row, character) -> dict:
    """Build the invention-maintenance half of one study entry's context.

    Nothing for every study but Steam & Gasgear, whose knowledge points double
    as a daily pool of maintenance points spent on built devices. The devices
    are the character's inventory items carrying ``props["invention"]``, so
    the list here is read off the inventory rather than off rows of its own:
    an item flagged but never allocated to still shows, at zero. The
    allocation rows are only storage for the numbers.

    Each device's daily cost comes from the catalogue at render time, so a
    rules change flows through without touching stored data. An item whose
    recorded invention has dropped out of the catalogue keeps its row with no
    cost or cap rather than vanishing.
    """
    from .sage import canonical_invention, invention_catalogue

    inventions = invention_catalogue(row.study)
    if inventions is None:
        return {"has_maintenance": False}

    allocations = {m.item_id: m.points for m in row.maintenance.all()}
    flagged = []
    flaggable = []
    for item in character.inventory.all():
        invention_name = (item.props or {}).get("invention")
        if invention_name:
            spec = canonical_invention(row.study, invention_name)
            flagged.append(
                {
                    "item_pk": item.pk,
                    "item_name": item.name,
                    "invention": spec.name if spec else invention_name,
                    "cost": spec.cost if spec else None,
                    "rank": spec.rank if spec else None,
                    "points": allocations.get(item.pk, 0),
                }
            )
        elif not item.currency:
            # Coin stacks are the one kind of item that can never be a device.
            flaggable.append(item)
    flagged.sort(key=lambda entry: (entry["item_name"].lower(), entry["item_pk"]))
    flaggable.sort(key=lambda item: item.name.lower())
    total = sum(entry["points"] for entry in flagged)

    groups: dict[str, list] = {}
    for invention in inventions:
        groups.setdefault(invention.rank, []).append(invention)
    return {
        "has_maintenance": True,
        "maintenance_items": flagged,
        "maintenance_total": total,
        "maintenance_pool": row.points,
        "maintenance_delta": row.points - total,
        # What assistants must cover for everything to hold, where the total
        # exceeds the character's own pool. Never negative: a template cannot
        # negate a number, so the view does the arithmetic.
        "maintenance_assist": max(0, total - row.points),
        "maintenance_flaggable": flaggable,
        "invention_groups": [
            {"rank": rank, "inventions": entries} for rank, entries in groups.items()
        ],
    }


def _build_sage_context(character, restore_message=None):
    """Build template context for the sage.html partial.

    restore_message: optional transient notice shown near the top of the
    section (e.g. after re-adding a hidden study restores its points).
    """
    from .sage import CLASS_FIELDS, sage_fields, sage_studies, sort_sage_entries

    rows = {
        r.study: r
        for r in character.sage_studies.filter(hidden=False).prefetch_related(
            "concentrations", "maintenance"
        )
    }
    sorted_entries = sort_sage_entries(
        {study: row.points for study, row in rows.items()},
        sort_keys=["name"],
    )
    ability_rows = {r.ability: r for r in character.sage_abilities.filter(hidden=False)}
    for entry in sorted_entries:
        row = rows[entry["name"]]
        entry["pk"] = row.pk
        entry["chosen"] = row.chosen
        entry.update(_concentration_entry(row, ability_rows))
        entry.update(_maintenance_entry(row, character))

    # Group entries by field. A study can belong to several fields — Beasts
    # sits in both Reverence and Legends & Folklore — and a character can
    # hold more than one of those, so it is listed under every field of theirs
    # that contains it. There is still one underlying row behind those
    # listings: any edit re-renders the whole section, so the copies can't
    # drift apart. A study in none of the character's fields falls back to the
    # catalogue's first listing for it.
    chosen_field_rows = list(character.chosen_fields.all())
    chosen_fields = {r.field for r in chosen_field_rows}
    char_class = (character.char_class or "").lower()
    character_fields = chosen_fields | set(CLASS_FIELDS.get(char_class, []))
    field_map = {}
    for entry in sorted_entries:
        study_info = sage_studies.get(entry["name"], {})
        study_fields = study_info.get("fields", [])
        matching = [f for f in study_fields if f in character_fields]
        for field in matching or [study_fields[0] if study_fields else "Other"]:
            field_map.setdefault(field, []).append(entry)
    sage_studies_by_field = [
        {"field": f, "entries": field_map[f], "chosen": f in chosen_fields}
        for f in sorted(field_map)
    ]
    # Fields the character has chosen but has no visible studies in yet still
    # need a heading, so the choice stays visible and can be un-ticked.
    for row in chosen_field_rows:
        if row.field not in field_map:
            sage_studies_by_field.append(
                {"field": row.field, "entries": [], "chosen": True}
            )
    sage_studies_by_field.sort(key=lambda group: group["field"])
    shown_fields = {group["field"] for group in sage_studies_by_field}

    sage_abilities = sort_sage_entries(
        {ability: row.points for ability, row in ability_rows.items()},
        sort_keys=["name"],
    )
    for entry in sage_abilities:
        row = ability_rows[entry["name"]]
        entry["pk"] = row.pk
        entry["source"] = row.source
        entry["study"] = row.study

    return {
        "character": character,
        "sage_studies_by_field": sage_studies_by_field,
        "sage_abilities": sage_abilities,
        # Fields that already have a heading carry their own Chosen checkbox,
        # so the Add Field picker only offers the ones not on the sheet at all.
        "addable_field_names": [f for f in sage_fields if f not in shown_fields],
        "all_study_names": sorted(sage_studies.keys()),
        "restore_message": restore_message,
    }


@login_required
@character_owner_required
@require_POST
def sage_field_chosen(request, pk):
    """Mark or unmark a sage field as chosen, addressing it by name.

    Both the Chosen checkbox on a field heading and the Add Field picker post
    here. The field is named rather than addressed by row pk because an
    un-chosen field has no row of its own: it earns its heading from the
    studies filed under it. Un-choosing keeps every one of those studies.
    """
    from .sage import CLASS_FIELDS, sage_fields

    character = get_object_or_404(Character, pk=pk)
    field_name = request.POST.get("field", "")
    if field_name not in sage_fields:
        return HttpResponse("Invalid field", status=400)

    if not request.POST.get("chosen"):
        character.chosen_fields.filter(field=field_name).delete()
        sage_ctx = _build_sage_context(character)
        sage_ctx["is_owner"] = True
        return render(request, "characters/partials/sage.html", sage_ctx)

    first_choice = not character.chosen_fields.exists()
    SageChosenField.objects.get_or_create(character=character, field=field_name)

    studies = list(sage_fields[field_name]["studies"])
    if first_choice:
        # Every character has points across all of their class's studies, so
        # the first choice seeds the whole class at once. Later choices only
        # bring in their own field's studies.
        studies += [
            s
            for class_field in CLASS_FIELDS.get(
                (character.char_class or "").lower(), []
            )
            for s in sage_fields[class_field]["studies"]
        ]
    # ignore_conflicts leaves any row the character already has alone, points
    # and all — which is what keeps a study shared by two fields (Beasts, say)
    # from being reset when the second of those fields is chosen.
    SageStudyPoints.objects.bulk_create(
        [
            SageStudyPoints(character=character, study=s, points=0)
            for s in dict.fromkeys(studies)
        ],
        ignore_conflicts=True,
    )

    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_study_chosen(request, pk, study_pk):
    """Mark or unmark a study as one of the character's chosen studies."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageStudyPoints, pk=study_pk, character=character)
    row.chosen = bool(request.POST.get("chosen"))
    row.save(update_fields=["chosen"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_study_points(request, pk, study_pk):
    """Update points for a single study row."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageStudyPoints, pk=study_pk, character=character)

    raw = request.POST.get("points")
    try:
        points = int(raw)
        if points < 0:
            raise ValueError
    except (TypeError, ValueError):
        return HttpResponse("Points must be a non-negative integer", status=400)

    row.points = points
    row.save(update_fields=["points"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_study_add(request, pk):
    """Add a new study row to the character's sage table."""
    from .sage import sage_studies

    character = get_object_or_404(Character, pk=pk)
    study = request.POST.get("study", "")

    if study not in sage_studies:
        return HttpResponse("Unknown study", status=400)

    row, _created = SageStudyPoints.objects.get_or_create(
        character=character, study=study, defaults={"points": 0}
    )
    restore_message = None
    if row.hidden:
        # Re-adding a soft-deleted study: un-hide it, keeping its retained points.
        row.hidden = False
        row.save(update_fields=["hidden"])
        restore_message = f"Restored {study} with {row.points} points from before."
    sage_ctx = _build_sage_context(character, restore_message=restore_message)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_study_hide(request, pk, study_pk):
    """Soft-delete a study row: hide it from the sheet but keep its points."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageStudyPoints, pk=study_pk, character=character)
    row.hidden = True
    row.save(update_fields=["hidden"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


def _existing_concentration_names(row, spec) -> set[str]:
    """Names already committed under a study, whichever model holds them."""
    if spec.are_abilities:
        return set(
            row.character.sage_abilities.filter(
                study=row.study, hidden=False
            ).values_list("ability", flat=True)
        )
    return set(
        row.concentrations.filter(hidden=False, granted=False).values_list(
            "name", flat=True
        )
    )


def _concentration_limit_refusal(row, spec, name: str) -> str | None:
    """Why this study cannot take another concentration, or None if it can.

    Re-adding something already on the study is never refused: it is a no-op
    that the add view turns into an un-hide, and counting it against the limit
    would make restoring a deleted bucket impossible at the cap.
    """
    existing = _existing_concentration_names(row, spec)
    if name in existing:
        return None
    if spec.max_chosen is not None and len(existing) >= spec.max_chosen:
        subject = "concentration" if spec.max_chosen == 1 else "concentrations"
        return f"{row.study} allows only {spec.max_chosen} chosen {subject}."
    if spec.block is not None:
        block = spec.block
        affordable = row.points // block
        if len(existing) >= affordable:
            needed = (len(existing) + 1) * block - row.points
            return (
                f"{row.study} grants one subject per {block} points. "
                + f"With {row.points} you can have {affordable}; "
                + f"you need {needed} more for another."
            )
    return None


@login_required
@character_owner_required
@require_POST
def sage_concentration_add(request, pk, study_pk):
    """Add a concentration to a study, as whichever kind of row it keeps them in.

    An "ability" study's concentrations are standalone sage abilities, so this
    creates a SageAbilityPoints stamped with the study's name; every other
    concentrated study gets a SageConcentration of its own. The name is accepted
    as typed even where the catalogue suggests a list, because Geography's
    buckets are the DM's loci and no list of those can exist.
    """
    from .sage import canonical_concentration, concentration_spec

    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageStudyPoints, pk=study_pk, character=character)
    spec = concentration_spec(row.study)
    if spec is None:
        return HttpResponse(f"{row.study} has no concentrations", status=400)

    name = canonical_concentration(row.study, request.POST.get("name", "").strip())
    if not name:
        return HttpResponse("Concentration name is required", status=400)
    # Checked ahead of the granted/chosen split so it covers every way in. A
    # study whose list the rules close takes nothing off it, however it arrives.
    if not spec.permits(name):
        return HttpResponse(
            f"{name} is not one of {row.study}'s concentrations. "
            + f"Choose one of: {', '.join(spec.choices)}.",
            status=400,
        )

    # The granted slot is the study's own — Law & Policy's theological law —
    # so it is exempt from the cap on what the player may choose, and there is
    # only ever one of it.
    granted = bool(request.POST.get("granted")) and spec.granted_label is not None
    if granted:
        if row.concentrations.filter(granted=True).exists():
            return HttpResponse(
                f"{row.study} already has its granted subject", status=400
            )
    else:
        refusal = _concentration_limit_refusal(row, spec, name)
        if refusal is not None:
            return HttpResponse(refusal, status=400)

    if spec.are_abilities:
        target, _created = SageAbilityPoints.objects.get_or_create(
            character=character,
            ability=name,
            defaults={"points": 0, "study": row.study},
        )
        # An ability that already existed loose gets adopted by the study rather
        # than refused: it is the same ability either way.
        if target.study != row.study:
            target.study = row.study
            target.save(update_fields=["study"])
    else:
        target, _created = SageConcentration.objects.get_or_create(
            study=row,
            name=name,
            defaults={"points": spec.block or 0, "granted": granted},
        )

    restore_message = None
    if target.hidden:
        target.hidden = False
        target.save(update_fields=["hidden"])
        restore_message = f"Restored {name} with {target.points} points from before."
    sage_ctx = _build_sage_context(character, restore_message=restore_message)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_concentration_points(request, pk, concentration_pk):
    """Update points for a single concentration row."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(
        SageConcentration, pk=concentration_pk, study__character=character
    )

    raw = request.POST.get("points")
    try:
        points = int(raw)
        if points < 0:
            raise ValueError
    except (TypeError, ValueError):
        return HttpResponse("Points must be a non-negative integer", status=400)

    row.points = points
    row.save(update_fields=["points"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_concentration_hide(request, pk, concentration_pk):
    """Soft-delete a concentration row: hide it but keep its points."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(
        SageConcentration, pk=concentration_pk, study__character=character
    )
    row.hidden = True
    row.save(update_fields=["hidden"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


def _sage_and_inventory_response(request, character):
    """Render the sage section with the inventory section riding along OOB.

    Flagging and unflagging a built invention changes the item's badge in the
    inventory table, so both sections must re-render from one response.
    """
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    sage_html = render(request, "characters/partials/sage.html", sage_ctx)
    sheet_ctx = _sheet_context(character, request.user)
    sheet_ctx["is_owner"] = True
    return HttpResponse(
        sage_html.content.decode() + _oob_section_html(request, sheet_ctx, "inventory")
    )


@login_required
@character_owner_required
@require_POST
def sage_invention_flag(request, pk, study_pk):
    """Mark one of the character's items as a built device of a study.

    "Built" is a fact about the item — its builder may be nobody Zingor knows
    of — so the mark is a props entry on the Item rather than a row pointing
    at a character. The catalogue entry it names is what prices the device's
    daily maintenance from then on.
    """
    from .sage import canonical_invention, invention_catalogue

    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageStudyPoints, pk=study_pk, character=character)
    if invention_catalogue(row.study) is None:
        return HttpResponse(f"{row.study} has no inventions", status=400)

    try:
        item_pk = int(request.POST.get("item"))
    except (TypeError, ValueError):
        return HttpResponse("Choose an item to mark", status=400)
    item = get_object_or_404(Item, pk=item_pk, owner=character)
    if (item.props or {}).get("invention"):
        return HttpResponse(
            f"{item.name} is already marked as a built invention", status=400
        )

    invention = canonical_invention(row.study, request.POST.get("invention", ""))
    if invention is None:
        return HttpResponse(f"That is not one of {row.study}'s inventions", status=400)

    props = dict(item.props or {})
    props["invention"] = invention.name
    item.props = props
    item.save(update_fields=["props"])
    return _sage_and_inventory_response(request, character)


@login_required
@character_owner_required
@require_POST
def sage_invention_unflag(request, pk, item_id):
    """Unmark a built invention, discarding maintenance pointed at it.

    The item itself stays in the inventory untouched. The maintenance rows go
    with the mark rather than being kept the way hidden concentrations keep
    their points: the allocation is a daily arrangement, not accumulated
    knowledge, so there is nothing worth restoring.
    """
    character = get_object_or_404(Character, pk=pk)
    item = get_object_or_404(Item, pk=item_id, owner=character)
    props = dict(item.props or {})
    if props.pop("invention", None) is None:
        return HttpResponse(
            f"{item.name} is not marked as a built invention", status=400
        )
    item.props = props
    item.save(update_fields=["props"])
    item.maintenance.all().delete()
    return _sage_and_inventory_response(request, character)


@login_required
@character_owner_required
@require_POST
def sage_maintenance_points(request, pk, study_pk, item_id):
    """Set the maintenance points a study row puts toward one built device.

    Capped at the device's daily cost — more would keep it no more operational
    — but never against the study's pool: assigning beyond the pool is how the
    sheet expresses that assistants are covering the difference.
    """
    from .sage import canonical_invention, invention_catalogue

    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageStudyPoints, pk=study_pk, character=character)
    if invention_catalogue(row.study) is None:
        return HttpResponse(f"{row.study} has no inventions", status=400)
    item = get_object_or_404(Item, pk=item_id, owner=character)
    invention_name = (item.props or {}).get("invention")
    if not invention_name:
        return HttpResponse(
            f"{item.name} is not marked as a built invention", status=400
        )

    raw = request.POST.get("points")
    try:
        points = int(raw)
        if points < 0:
            raise ValueError
    except (TypeError, ValueError):
        return HttpResponse("Points must be a non-negative integer", status=400)
    invention = canonical_invention(row.study, invention_name)
    if invention is not None and points > invention.cost:
        return HttpResponse(
            f"{invention.name} takes at most {invention.cost} MP per day",
            status=400,
        )

    InventionMaintenance.objects.update_or_create(
        study=row, item=item, defaults={"points": points}
    )
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_ability_points(request, pk, ability_pk):
    """Update points for a single standalone sage ability row."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageAbilityPoints, pk=ability_pk, character=character)

    raw = request.POST.get("points")
    try:
        points = int(raw)
        if points < 0:
            raise ValueError
    except (TypeError, ValueError):
        return HttpResponse("Points must be a non-negative integer", status=400)

    row.points = points
    row.save(update_fields=["points"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


SAGE_ABILITY_EDITABLE_FIELDS = {"ability", "source"}


def _sage_ability_entry(row) -> dict:
    """The display-cell context shape used by both the section render and the
    row-level swap (matches the dicts built in _sheet_context's sage_abilities)."""
    return {"pk": row.pk, "name": row.ability, "source": row.source}


def _sage_ability_field_display(request, character, row, field_name):
    """Render a single sage-ability display cell (ability or source) to a response."""
    ctx = {
        "character": character,
        "entry": _sage_ability_entry(row),
        "field_name": field_name,
    }
    return render(request, "characters/partials/sage_ability_field.html", ctx)


@login_required
@character_owner_required
@require_GET
def edit_sage_ability_field(request, pk, ability_pk):
    """Return an inline edit form for one freetext field of a standalone ability."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageAbilityPoints, pk=ability_pk, character=character)
    field_name = request.GET.get("field", "")
    if field_name not in SAGE_ABILITY_EDITABLE_FIELDS:
        return HttpResponse("Invalid field", status=400)
    ctx = {
        "character": character,
        "entry": _sage_ability_entry(row),
        "field_name": field_name,
        "current_value": getattr(
            row, "ability" if field_name == "ability" else "source"
        ),
    }
    return render(request, "characters/partials/sage_ability_edit_field.html", ctx)


@login_required
@character_owner_required
def sage_ability_field(request, pk, ability_pk):
    """Show or update one freetext field of a standalone sage ability.

    Renders only the single edited cell (not the whole sage section) so editing
    one field never disturbs an in-progress edit of the sibling cell. A GET
    re-renders the display span (used to cancel an edit); a POST validates and
    saves the one field first. Standalone abilities feed no derived stats, so
    there are no cross-section out-of-band updates.
    """
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageAbilityPoints, pk=ability_pk, character=character)

    if request.method == "POST":
        field_name = request.POST.get("field_name", "")
        if field_name not in SAGE_ABILITY_EDITABLE_FIELDS:
            return HttpResponse("Invalid field", status=400)
        raw_value = request.POST.get("value", "").strip()
        if field_name == "ability":
            if not raw_value:
                return HttpResponse("Ability name is required", status=400)
            if raw_value != row.ability:
                clash = (
                    SageAbilityPoints.objects.filter(
                        character=character, ability=raw_value
                    )
                    .exclude(pk=row.pk)
                    .exists()
                )
                if clash:
                    return HttpResponse(
                        f"You already have an ability named {raw_value}.", status=400
                    )
                row.ability = raw_value
                row.save(update_fields=["ability"])
        else:
            if raw_value != row.source:
                row.source = raw_value
                row.save(update_fields=["source"])
    else:
        field_name = request.GET.get("field", "")
        if field_name not in SAGE_ABILITY_EDITABLE_FIELDS:
            return HttpResponse("Invalid field", status=400)

    return _sage_ability_field_display(request, character, row, field_name)


@login_required
@character_owner_required
@require_POST
def sage_ability_add(request, pk):
    """Add a new standalone sage ability row (freetext name, optional source)."""
    character = get_object_or_404(Character, pk=pk)
    ability = request.POST.get("ability", "").strip()
    source = request.POST.get("source", "").strip()

    if not ability:
        return HttpResponse("Ability name is required", status=400)

    row, _created = SageAbilityPoints.objects.get_or_create(
        character=character, ability=ability, defaults={"points": 0, "source": source}
    )
    restore_message = None
    if row.hidden:
        # Re-adding a soft-deleted ability: un-hide it, keeping its retained points.
        row.hidden = False
        row.save(update_fields=["hidden"])
        restore_message = f"Restored {ability} with {row.points} points from before."
    sage_ctx = _build_sage_context(character, restore_message=restore_message)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


@login_required
@character_owner_required
@require_POST
def sage_ability_hide(request, pk, ability_pk):
    """Soft-delete a standalone sage ability row: hide it but keep its points."""
    character = get_object_or_404(Character, pk=pk)
    row = get_object_or_404(SageAbilityPoints, pk=ability_pk, character=character)
    row.hidden = True
    row.save(update_fields=["hidden"])
    sage_ctx = _build_sage_context(character)
    sage_ctx["is_owner"] = True
    return render(request, "characters/partials/sage.html", sage_ctx)


# --- Wiki export ---


@login_required
def wiki_export(request, pk):
    character = get_object_or_404(Character, pk=pk)
    from .wiki_export import character_to_wiki as _character_to_wiki

    wiki_text = _character_to_wiki(character)
    return render(
        request, "characters/partials/wiki_modal.html", {"wiki_text": wiki_text}
    )


# --- Treasure splitting ---


def _share_holders() -> list[Character]:
    """Every active character that could draw from a hoard, best candidates first.

    Primaries and henchmen are the party proper and come first pre-checked;
    followers, hirelings and pets follow unchecked, because they draw a share
    only when the party says so. Each character carries the `fel` and `drawn`
    the form needs: fighter-equivalent level puts every class on one XP scale,
    which is how this party divides treasure — one share per FEL (see #88).
    """
    characters = list(
        Character.objects.active()
        .select_related("user", "user__profile")
        .order_by("user__username", "name")
    )
    party_kinds = ["primary", "hench"]
    characters.sort(key=lambda char: char.kind not in party_kinds)
    for char in characters:
        char.fel = rules.fighter_equivalent_level(char.xp)
        char.in_party = char.kind in party_kinds
        # A character with no XP yet has no FEL to default to, so it starts on
        # the smallest share anyone can draw rather than on a blank box.
        char.drawn = char.fel if char.fel is not None else 1
    return characters


@login_required
@staff_required
@require_GET
def treasure(request):
    """The hoard splitter: paste a hoard, pick who draws from it, divide it up."""
    return render(
        request,
        "characters/treasure.html",
        {"share_holders": _share_holders()},
    )


@login_required
@staff_required
@require_POST
def treasure_split(request):
    """Divide one submitted hoard, rendering the shares partial.

    Nothing is saved: a division is a calculation the DM reads off the screen
    and applies by hand, so re-submitting the form is how you change it.
    """
    holders = {str(char.pk): char for char in _share_holders()}
    chosen = [pk for pk in request.POST.getlist("recipient") if pk in holders]
    shares, errors = _shares_drawn(request, chosen, holders)
    try:
        items = parse_hoard(request.POST.get("hoard", ""))
    except HoardError as exc:
        items = {}
        errors.append(f"Hoard: {exc}")
    if not chosen:
        errors.append("Check at least one character to divide the hoard among.")
    if errors:
        return render(
            request, "characters/partials/treasure_shares.html", {"errors": errors}
        )
    split = split_treasure_by_share(shares, items)
    return render(
        request,
        "characters/partials/treasure_shares.html",
        _split_context(split, shares, items, holders),
    )


@login_required
@staff_required
@require_POST
def treasure_move(request):
    """Hand one item to a different recipient, leaving the rest of the division be.

    Totals are recomputed from the adjusted assignment rather than re-divided:
    re-running the splitter would undo the very move being made. Dividing the
    hoard again is how you go back to what the algorithm wanted.
    """
    holders = {str(char.pk): char for char in _share_holders()}
    chosen = [pk for pk in request.POST.getlist("recipient") if pk in holders]
    shares, errors = _shares_drawn(request, chosen, holders)
    held_by, items, division_errors = _submitted_division(request, chosen)
    errors += division_errors
    if not chosen:
        errors.append("Check at least one character to divide the hoard among.")
    if not errors:
        errors += _apply_move(request, held_by, chosen)
    if errors:
        return render(
            request, "characters/partials/treasure_shares.html", {"errors": errors}
        )
    # Every chosen recipient gets an entry, so somebody whose last item was just
    # dragged away still shows up — and stays a target to drag one back onto.
    split: dict[str, dict[str, int]] = {pk: {} for pk in chosen}
    for name, pk in held_by.items():
        split[pk][name] = items[name]
    split = {pk: _by_value(share) for pk, share in split.items()}
    context = _split_context(split, shares, items, holders)
    return render(
        request,
        "characters/partials/treasure_shares.html",
        {**context, "hand_edited": True},
    )


def _submitted_division(
    request, chosen: list[str]
) -> tuple[dict[str, str], dict[str, int], list[str]]:
    """Read the division the page is showing back off the form it posted.

    Nothing about a division is stored, so the rendered page is its only record:
    each item posts its name, its XP and its holder, and those three parallel
    lists stitch back into an item -> holder map and the hoard they came from.
    """
    names = request.POST.getlist("item-name")
    values = request.POST.getlist("item-xp")
    pks = request.POST.getlist("item-holder")
    stale = ["The division on the page is out of date. Divide the hoard again."]
    if not names or not len(names) == len(values) == len(pks):
        return {}, {}, stale
    held_by: dict[str, str] = {}
    items: dict[str, int] = {}
    for name, value, pk in zip(names, values, pks, strict=True):
        if pk not in chosen:
            return {}, {}, stale
        try:
            items[name] = int(value)
        except ValueError:
            return {}, {}, stale
        held_by[name] = pk
    return held_by, items, []


def _apply_move(request, held_by: dict[str, str], chosen: list[str]) -> list[str]:
    """Move the dragged item to its new holder, reporting a move that can't land.

    A submission naming neither is a plain recompute, which is allowed: it
    leaves the division exactly as it was.
    """
    name = request.POST.get("move-item", "")
    destination = request.POST.get("move-to", "")
    if not name and not destination:
        return []
    if name not in held_by:
        return [f"Cannot move {name!r}: it is not in this division."]
    if destination not in chosen:
        return [f"Cannot move {name!r} to somebody who is not drawing a share."]
    held_by[name] = destination
    return []


def _by_value(share: dict[str, int]) -> dict[str, int]:
    """One recipient's items, most valuable first, as the splitter itself orders them."""
    return dict(sorted(share.items(), key=lambda kv: (-kv[1], kv[0])))


def _shares_drawn(
    request, chosen: list[str], holders: dict[str, Character]
) -> tuple[dict[str, int], list[str]]:
    """Read each chosen character's editable share count, keyed by their pk.

    Keyed by pk rather than by name because two characters may well share a
    name, and the splitter would silently divide among the wrong number of
    recipients if one overwrote the other.
    """
    shares: dict[str, int] = {}
    errors: list[str] = []
    for pk in chosen:
        raw = request.POST.get(f"shares-{pk}", "").strip()
        try:
            drawn = int(raw)
        except ValueError:
            errors.append(f"{holders[pk]}: {raw!r} is not a whole number of shares.")
            continue
        if drawn < 1:
            errors.append(f"{holders[pk]}: shares must be at least 1, not {drawn}.")
            continue
        shares[pk] = drawn
    return shares, errors


def _split_context(
    split: dict[str, dict[str, int]],
    shares: dict[str, int],
    items: dict[str, int],
    holders: dict[str, Character],
) -> dict:
    """Lay one division out for the template: a row per recipient, plus totals."""
    total = sum(items.values())
    drawn = sum(shares.values())
    # Only XP *per share* is comparable when recipients draw different numbers
    # of shares, so that — not each recipient's XP — is what the spread measures.
    per_share = {
        pk: Fraction(sum(share.values()), shares[pk]) for pk, share in split.items()
    }
    rows = [
        {
            "character": holders[pk],
            "shares": shares[pk],
            "xp": sum(share.values()),
            "per_share": round(per_share[pk]),
            # How far off a share this size would be if treasure were divisible.
            "vs_fair": sum(share.values()) - round(Fraction(total * shares[pk], drawn)),
            "items": [{"name": name, "xp": xp} for name, xp in share.items()],
        }
        for pk, share in split.items()
    ]
    return {
        "rows": rows,
        "total_xp": total,
        "item_count": len(items),
        "shares_drawn": drawn,
        "fair_share": round(Fraction(total, drawn)),
        "spread": round(max(per_share.values()) - min(per_share.values())),
    }


# --- Feedback ---


@login_required
def feedback(request):
    if request.method == "POST":
        form = FeedbackForm(request.POST)
        if form.is_valid():
            user = request.user
            body = (
                f"{form.cleaned_data['description']}"
                f"\n\n---\n*Submitted by {user.username}*"
            )

            repo = django_settings.GITHUB_FEEDBACK_REPO
            token = django_settings.GITHUB_FEEDBACK_TOKEN
            if not repo or not token:
                logger.error("GITHUB_FEEDBACK_REPO or GITHUB_FEEDBACK_TOKEN not set")
                messages.error(
                    request,
                    "Feedback system is not configured. Please contact the developer.",
                )
                return redirect("characters:feedback")

            payload = json.dumps(
                {
                    "title": form.cleaned_data["title"],
                    "body": body,
                    "labels": ["user-feedback"],
                    "assignees": ["maxwelljoslyn"],
                }
            ).encode()
            req = Request(
                f"https://api.github.com/repos/{repo}/issues",
                data=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                urlopen(req)
                messages.success(request, "Thanks! Your feedback has been submitted.")
            except Exception:
                logger.exception("Failed to create GitHub issue")
                messages.error(
                    request,
                    "Something went wrong submitting your feedback. Please try again.",
                )
            return redirect("characters:feedback")
    else:
        form = FeedbackForm()
    return render(request, "characters/feedback.html", {"form": form})
