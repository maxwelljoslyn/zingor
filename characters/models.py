"""Models for the characters app."""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from .fields import PintField
from .units import D, u


class Profile(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    email_confirmed = models.BooleanField(default=False)
    # Blank means "use the username"; see the `display_name` template filter.
    display_name = models.CharField(max_length=150, blank=True, default="")

    def __str__(self):
        return f"{self.user.username} profile"


class LayoutOrder(models.Model):
    """One user's position for a single key within an ordering scope.

    A *scope* is an independently-orderable list on the character sheet: a section
    key like "abilities" for that section's rows (and, later, "sections" for the
    section order itself). The full order for a (user, scope) is its rows sorted
    by `position`. This is a per-user display preference, applied whenever the
    user views any character sheet.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="layout_orders",
    )
    scope = models.CharField(max_length=50)
    key = models.CharField(max_length=50)
    position = models.PositiveIntegerField()

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "scope", "key"], name="uniq_layout_user_scope_key"
            )
        ]

    def __str__(self):
        return f"{self.user.username} {self.scope}: {self.key}@{self.position}"


class CharacterQuerySet(models.QuerySet):
    def active(self):
        """Only characters the player has not marked inactive (dead, retired, …)."""
        return self.filter(is_active=True)

    def wiki_synced(self):
        """Characters whose data should be pulled from their Adventure wiki page."""
        return (
            self.filter(sync_from_wiki=True)
            .exclude(wiki_url__isnull=True)
            .exclude(wiki_url="")
        )


class Character(models.Model):
    """A player character. Wide table with nullable columns so the sheet can start empty."""

    objects = CharacterQuerySet.as_manager()

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="characters",
    )
    name = models.CharField(max_length=200, default="", blank=True)

    # What role this character plays in the party. Primary characters and their
    # henchmen are the party proper; followers, hirelings, and pets are the
    # supporting cast. Used to split the homepage roster.
    KIND_CHOICES = [
        ("primary", "Primary"),
        ("hench", "Henchman"),
        ("follower", "Follower"),
        ("hireling", "Hireling"),
        ("pet", "Pet"),
    ]
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default="primary")

    # Active status. Players mark a character inactive when it dies, retires, etc.;
    # inactive characters drop out of the active party views but are not deleted.
    is_active = models.BooleanField(default=True)

    # Identity
    race = models.CharField(max_length=100, null=True, blank=True)
    sex = models.CharField(max_length=20, null=True, blank=True)
    char_class = models.CharField(max_length=100, null=True, blank=True)
    level = models.IntegerField(null=True, blank=True)
    xp = models.IntegerField(null=True, blank=True)

    # Player-uploaded portrait, shown at the top of the sheet's left rail. The
    # file lives under MEDIA_ROOT and is served by the character_picture view.
    picture = models.ImageField(upload_to="character-pictures/", null=True, blank=True)

    # Link to the character's page on the Adventure wiki, surfaced on the sheet.
    wiki_url = models.URLField(null=True, blank=True)
    # When True (and wiki_url is set), the periodic job treats the wiki page as
    # the source of truth and overwrites synced fields/spells/studies each run.
    sync_from_wiki = models.BooleanField(default=False)
    # Human-readable warnings from the most recent sync — the values and records
    # the parser refused to guess at. Replaced wholesale each run, so the list
    # always describes the page as it stands rather than accumulating history.
    sync_warnings = models.JSONField(default=list, blank=True)
    # When that sync ran, so the sheet can date the warnings above. Only a sync
    # that fetched and parsed the page sets it; a failed fetch leaves the last
    # good timestamp alone.
    last_synced_at = models.DateTimeField(null=True, blank=True)

    # Ability scores (base values, before modifiers)
    strength = models.IntegerField(null=True, blank=True)
    percentile_strength = models.IntegerField(null=True, blank=True)
    dexterity = models.IntegerField(null=True, blank=True)
    constitution = models.IntegerField(null=True, blank=True)
    intelligence = models.IntegerField(null=True, blank=True)
    wisdom = models.IntegerField(null=True, blank=True)
    charisma = models.IntegerField(null=True, blank=True)

    # Physical
    height = PintField(null=True, blank=True)
    weight = PintField(null=True, blank=True)

    # HP
    current_hp = models.IntegerField(null=True, blank=True)

    # Combat. Stored, not derived: computing AC from worn armor/shields would
    # have to model padding-underneath rules, degraded armor, spell effects,
    # etc. (see issue #39), so the player just records the final number.
    armor_class = models.IntegerField(null=True, blank=True)
    # Recorded THAC0, for characters the class tables can't place: hirelings and
    # other unlevelled characters, who have no class or level to look THAC0 up
    # by. Ignored whenever class and level are both set (see rules.effective_thac0).
    thac0 = models.IntegerField(null=True, blank=True)

    # Encumbrance tuning
    encumbrance_multiplier = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("1.0")
    )

    # Freeform
    notes = models.TextField(blank=True, default="")
    background = models.TextField(blank=True, default="")
    appearance = models.TextField(blank=True, default="")

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return self.name or f"Character #{self.pk}"

    @staticmethod
    def _height_to_feet_inches(height):
        """Split a height Quantity into (feet, inches) integers/Decimals.

        Inches are returned as an int when whole, else as a Decimal.
        """
        total = height.to(u.inch).magnitude
        feet = int(total // 12)
        rem = total - feet * 12
        inches = int(rem) if rem == int(rem) else rem
        return feet, inches

    @property
    def height_display(self):
        """Human-readable height, e.g. `5' 7"` (None if unset)."""
        h = self.height
        if h is None:
            return None
        feet, inches = self._height_to_feet_inches(h)
        if inches:
            return f"{feet}' {inches}\""
        return f"{feet}'"

    # --- Ability score helpers ---

    ABILITY_NAMES = [
        "strength",
        "dexterity",
        "constitution",
        "intelligence",
        "wisdom",
        "charisma",
    ]

    def current_ability_score(self, ability, context=None):
        """Base score + sum of active Condition modifiers targeting that ability.

        context: if provided, include conditions with matching scope alongside
        unscoped conditions. If None, only unscoped conditions are included.
        """
        base = getattr(self, ability)
        if base is None:
            return None
        qs = self.conditions.filter(
            modifier_type="ability", target=ability, is_active=True
        )
        if context is not None:
            qs = qs.filter(
                models.Q(scope__isnull=True)
                | models.Q(scope="")
                | models.Q(scope=context)
            )
        else:
            qs = qs.filter(models.Q(scope__isnull=True) | models.Q(scope=""))
        mods = qs.aggregate(total=models.Sum("value"))["total"]
        return base + (mods or 0)

    def current_strength_and_percentile(self, context=None):
        """Effective (strength, percentile) after applying modifiers.

        Uses the AD&D rule: at the 18 boundary, each +1 modifier becomes
        +10% percentile instead of +1 score.
        """
        from . import rules

        base = self.strength
        if base is None:
            return None, None
        qs = self.conditions.filter(
            modifier_type="ability", target="strength", is_active=True
        )
        if context is not None:
            qs = qs.filter(
                models.Q(scope__isnull=True)
                | models.Q(scope="")
                | models.Q(scope=context)
            )
        else:
            qs = qs.filter(models.Q(scope__isnull=True) | models.Q(scope=""))
        modifier_sum = qs.aggregate(total=models.Sum("value"))["total"] or 0
        return rules.effective_strength(base, self.percentile_strength, modifier_sum)

    def universal_ability_modifier(self, ability):
        """Net sum of active, unscoped ("universal") ability modifiers.

        Scoped conditions (e.g. encumbrance-only) are excluded: they don't
        change the character's general ability score, only a specific derived
        context. For percentile Strength this raw sum can differ from the
        change in effective score (a +1 at 18 shifts percentile, not score).
        """
        qs = self.conditions.filter(
            modifier_type="ability", target=ability, is_active=True
        ).filter(models.Q(scope__isnull=True) | models.Q(scope=""))
        return qs.aggregate(total=models.Sum("value"))["total"] or 0

    # --- HP ---

    @property
    def maximum_hp(self):
        """Calculate max HP from hit dice. Delegates to rules module."""
        from . import rules

        hit_dice = list(self.hit_dice.values("level", "die_type", "roll", "con_bonus"))
        bonus_hp = sum(b.amount for b in self.bonus_hit_points.all())
        if not hit_dice and not bonus_hp:
            return None
        return rules.maximum_hp(hit_dice, self.char_class, bonus_hp=bonus_hp)

    # --- Money ---
    # Coins live in the inventory as money items (Item.currency), so wealth is
    # derived by summing stacks wherever they are — carried, stashed, or nested.

    def _coin_total(self, currency):
        """Total coins of one currency across all money items, as a Quantity."""
        total = self.inventory.filter(currency=currency).aggregate(
            total=models.Sum("quantity")
        )["total"]
        return D(total or 0) * getattr(u, currency)

    @property
    def gp(self):
        return self._coin_total("gp")

    @property
    def sp(self):
        return self._coin_total("sp")

    @property
    def cp(self):
        return self._coin_total("cp")

    @property
    def money(self):
        """Total money across all currencies, in copper (convertible, e.g. .to(u.gp)).

        Summed in the smallest coin so every conversion is a whole-number
        multiplication: adding 5 cp to a gold total would divide by 192 and
        leave a repeating fraction behind.
        """
        return self.gp.to(u.cp) + self.sp.to(u.cp) + self.cp

    # --- Encumbrance ---

    @property
    def weight_of_carried_items(self):
        """Weight of carried inventory items, coins included."""
        total = D(0) * u.lb
        # Iterate .all() and filter in Python so a primed inventory prefetch
        # cache is reused; a queryset .filter() bypasses the cache and, via the
        # carried_weight recursion below, re-queries every container (N+1). When
        # the cache is not primed this is one query for all items (see
        # views._stitch_container_tree / _sheet_context).
        for item in self.inventory.all():
            if item.is_carried and item.container_id is None:
                total += item.carried_weight
        return total

    @property
    def current_encumbrance(self):
        """Total weight of everything carried."""
        return self.weight_of_carried_items

    @property
    def max_encumbrance(self):
        """Maximum encumbrance based on strength and body weight."""
        from . import rules

        if self.strength is not None and self.weight:
            eff_str, eff_pct = self.current_strength_and_percentile(
                context="encumbrance"
            )
            return rules.maximum_encumbrance(
                eff_str or 0,
                eff_pct,
                D(self.weight.magnitude),
                self.encumbrance_multiplier,
            )
        return None

    @property
    def percent_encumbered(self):
        max_enc = self.max_encumbrance
        if max_enc is None or max_enc.magnitude == 0:
            return None
        return (self.current_encumbrance / max_enc) * 100

    BASE_AP = 5

    @property
    def current_action_points(self):
        """Current AP after encumbrance penalties."""
        from . import rules

        max_enc = self.max_encumbrance
        return rules.action_points(self.current_encumbrance, max_enc, self.BASE_AP)

    @property
    def ap_tiers(self):
        """List of (weight_threshold, ap_value) for each encumbrance tier.

        Returns None if max encumbrance is unknown.
        """
        max_enc = self.max_encumbrance
        if max_enc is None:
            return None
        num_tiers = self.BASE_AP
        # max_enc is a pint Quantity; extract plain float so arithmetic produces plain numbers
        max_enc_val = float(max_enc.magnitude)
        tier_size = max_enc_val / num_tiers
        # at each tier boundary, character loses one AP
        return [(tier_size * i, self.BASE_AP - i) for i in range(1, num_tiers)]


class HitDie(models.Model):
    """A single hit die roll. Can be a level-up hit die or a bodymass hit die."""

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="hit_dice"
    )
    level = models.IntegerField(null=True, blank=True)  # null for bodymass dice
    die_type = models.CharField(max_length=10)  # "d4", "d6", "d8", "d10", "d12"
    roll = models.IntegerField()
    con_bonus = models.IntegerField(default=0)
    is_bodymass = models.BooleanField(default=False)

    class Meta:
        ordering = ["is_bodymass", "level"]

    def __str__(self):
        if self.is_bodymass:
            return f"Bodymass: {self.die_type} → {self.roll}"
        return f"Level {self.level}: {self.die_type} → {self.roll} (+{self.con_bonus})"


class BonusHitPoints(models.Model):
    """Arbitrary additional hit points beyond hit dice, with a note explaining
    their source (e.g. a soldier at arms whose HP exceeds bodymass but falls
    short of a full additional hit die).
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="bonus_hit_points"
    )
    amount = models.PositiveIntegerField(validators=[MinValueValidator(1)])
    note = models.CharField(max_length=200)

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return f"+{self.amount} ({self.note})"


class Spell(models.Model):
    """A spell known by a character."""

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="spells"
    )
    name = models.CharField(max_length=200)
    level = models.IntegerField()
    is_memorized = models.BooleanField(default=True)

    class Meta:
        unique_together = ("character", "name")
        ordering = ["level", "name"]

    def __str__(self):
        return f"{self.name} (L{self.level})"


class Condition(models.Model):
    """An active condition or modifier on a character."""

    MODIFIER_TYPES = [
        ("ability", "Ability"),
        ("weight", "Weight"),
        ("action_point", "Action Point"),
    ]

    SCOPE_CHOICES = [
        ("encumbrance", "Encumbrance"),
    ]

    # Ability conditions target one of the six ability scores. The stored value
    # must exactly match a lowercase ability name (see current_ability_score),
    # so the UI offers this closed set rather than free text.
    ABILITY_TARGET_CHOICES = [
        (name, name.capitalize()) for name in Character.ABILITY_NAMES
    ]

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="conditions"
    )
    modifier_type = models.CharField(max_length=20, choices=MODIFIER_TYPES)
    target = models.CharField(max_length=50, null=True, blank=True)
    value = models.IntegerField()
    source = models.CharField(max_length=200)
    scope = models.CharField(
        max_length=50, choices=SCOPE_CHOICES, null=True, blank=True
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        sign = "+" if self.value >= 0 else ""
        target_str = f" to {self.target}" if self.target else ""
        return f"{sign}{self.value}{target_str} ({self.source})"


class Item(models.Model):
    """An item in a character's inventory.

    A row with `currency` set is a stack of coins: its per-coin weight comes
    from the rules tables (never stored, hence weight must be NULL) and its
    quantity is the coin count.
    """

    CURRENCY_CHOICES = [
        ("gp", "gold pieces"),
        ("sp", "silver pieces"),
        ("cp", "copper pieces"),
    ]

    owner = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="inventory"
    )
    name = models.CharField(max_length=200)
    weight = PintField(default="0 oz", null=True, blank=True)
    currency = models.CharField(
        max_length=2, choices=CURRENCY_CHOICES, null=True, blank=True
    )
    unit = PintField(default="1 item")
    container = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="contents"
    )
    is_container = models.BooleanField(default=False)
    capacity = PintField(null=True, blank=True)
    is_carried = models.BooleanField(default=True)
    # Where a not-carried item is. Ownership of the stuff and ownership of the
    # place are separate facts ("my strongbox, in our shared cellar"), so the
    # owner stays required and the place is a nullable link, to either a parcel
    # or a building, never both. A not-carried item with neither set is stashed
    # somewhere unnamed: the state every not-carried item was in before
    # parcels/buildings existed, still wanted for "left it at an inn". A room
    # of a building (see Room) is a third place, set instead of the building.
    location_parcel = models.ForeignKey(
        "Parcel",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stored_items",
    )
    location_building = models.ForeignKey(
        "Building",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stored_items",
    )
    location_room = models.ForeignKey(
        "Room",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stored_items",
    )
    is_worn = models.BooleanField(default=False)
    quantity = models.IntegerField(default=1)
    props = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1),
                name="item_quantity_gte_1",
            ),
            # Contents point at a single container row, so containers can't stack.
            models.CheckConstraint(
                condition=models.Q(is_container=False) | models.Q(quantity=1),
                name="item_container_quantity_1",
            ),
            # Coin weight is derived from the rules tables, so storing one is a bug;
            # and a coin stack can't hold other items.
            models.CheckConstraint(
                condition=models.Q(currency__isnull=True)
                | models.Q(weight__isnull=True, is_container=False),
                name="item_money_no_weight_no_container",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    location_parcel__isnull=True, location_building__isnull=True
                )
                | models.Q(location_parcel__isnull=True, location_room__isnull=True)
                | models.Q(location_building__isnull=True, location_room__isnull=True),
                name="item_at_most_one_location",
            ),
            # An item at a parcel/building is by definition not on the character.
            models.CheckConstraint(
                condition=models.Q(is_carried=False)
                | models.Q(
                    location_parcel__isnull=True,
                    location_building__isnull=True,
                    location_room__isnull=True,
                ),
                name="item_carried_has_no_location",
            ),
        ]

    # The two locations that are not a parcel/building, as the keys the
    # sheet's Location control posts; a parcel/building is keyed "<kind>-<pk>".
    CARRIED = "carried"
    STASHED = "stashed"

    def __str__(self):
        return self.name

    @property
    def location(self):
        """The parcel, building or room this item is kept at, or None.

        Reads the ids first so a row without a location costs no query.
        """
        if self.location_room_id is not None:
            return self.location_room
        if self.location_building_id is not None:
            return self.location_building
        if self.location_parcel_id is not None:
            return self.location_parcel
        return None

    @property
    def whereabouts(self):
        """Where the item is, in the terms ``move_to`` takes: ``CARRIED``,
        ``STASHED``, or the Parcel, Building or Room it is kept at."""
        if self.is_carried:
            return self.CARRIED
        return self.location or self.STASHED

    @property
    def location_key(self) -> str:
        """Where the item is, as the sheet's Location control keys it."""
        where = self.whereabouts
        if isinstance(where, str):
            return where
        return f"{where.kind}-{where.pk}"

    def move_to(self, where) -> None:
        """Put the item on the character (``CARRIED``), somewhere unnamed
        (``STASHED``), or at a Parcel, Building or Room. Does not save.

        Leaving the character's person also takes the item off (``is_worn``),
        the same rule the sheet applies when Carried is unticked.
        """
        self.is_carried = where == self.CARRIED
        self.location_parcel = where if isinstance(where, Parcel) else None
        self.location_building = where if isinstance(where, Building) else None
        self.location_room = where if isinstance(where, Room) else None
        if not self.is_carried:
            self.is_worn = False

    # Every column move_to may change, for save(update_fields=...).
    LOCATION_FIELDS = [
        "is_carried",
        "is_worn",
        "location_parcel",
        "location_building",
        "location_room",
    ]

    def _get_weight_quantity(self):
        """Per-unit weight as a Pint Quantity, handling string values.

        Money items derive their per-coin weight from the rules tables; their
        stored weight is NULL by constraint.
        """
        if self.currency:
            from . import rules

            return rules.coin_weight(self.currency)
        w = self.weight
        if w is None:
            return D(0) * u.oz
        if isinstance(w, str):
            from .fields import PintField

            field = PintField()
            return field.to_python(w)
        return w

    @property
    def unit_weight(self):
        """Public per-unit weight, e.g. for the "(X each)" note on stacks."""
        return self._get_weight_quantity()

    @property
    def adjusted_weight(self):
        """Stack weight: per-unit weight × quantity, scaled by percent_left."""
        w = self._get_weight_quantity() * self.quantity
        percent_left = self.props.get("percent_left") if self.props else None
        if percent_left is None:
            return w
        return w * (D("0.01") * D(str(percent_left)))

    @property
    def total_weight(self):
        """Physical weight including all contents (recursive for containers)."""
        total = self.adjusted_weight
        for content in self.contents.all():
            total += content.total_weight.to(total.units)
        return total

    @property
    def total_weight_oz(self) -> D:
        """Total weight converted to ounces, for uniform numeric comparison."""
        return self.total_weight.to(u.oz).magnitude

    @property
    def contents_weight(self):
        """Weight of everything inside this container, the container itself excluded."""
        total = D(0) * u.oz
        for content in self.contents.all():
            total += content.total_weight.to(u.oz)
        return total

    @property
    def contents_count(self) -> int:
        """How many things are inside this container, stacks counted by their size.

        Only the direct contents: anything deeper is filling up the nested
        container instead. Uses .all() rather than a queryset filter for the
        same prefetch-cache reason as carried_weight.
        """
        return sum(content.quantity for content in self.contents.all())

    @property
    def capacity_used_pct(self) -> D | None:
        """Percent of this container's capacity its contents take up.

        A capacity in weight is filled by the contents' weight; one counted in
        `item` (a quiver holding 20 arrows, a belt holding 2 things) is filled
        by how many things are inside. None when there is nothing to measure
        against: no capacity recorded, or a capacity given as a volume (a
        waterskin in pints, say), since items carry a weight and a count but no
        volume. Values above 100 are returned as-is: an overfull container is
        worth showing rather than clamping away.
        """
        cap = self.capacity
        if cap is None or cap.magnitude <= 0:
            return None
        if cap.check("[mass]"):
            return (self.contents_weight.to(cap.units) / cap * 100).magnitude
        if cap.check("[objects]"):
            return (D(self.contents_count) * u.item / cap * 100).magnitude
        return None

    @property
    def carried_weight(self):
        """Weight including contents, counting only carried items (recursive).

        Unlike total_weight, contents flagged is_carried=False are skipped, so
        nested items are treated consistently with top-level items when summing
        a character's encumbrance.
        """
        total = self.adjusted_weight
        # Filter carried contents in Python rather than with .contents.filter():
        # a queryset filter bypasses any primed prefetch cache, re-querying once
        # per container (N+1), whereas .all() is cache-served when contents were
        # prefetched (see views._stitch_container_tree).
        for content in self.contents.all():
            if content.is_carried:
                total += content.carried_weight.to(total.units)
        return total


class RealEstate(models.Model):
    """Shared shape of a parcel and a building: a named place the party owns.

    Ownership is a set of characters, not of users: "Bela owns the mill" is a
    fact about Bela, and one player may run two characters. The right to edit
    the real estate is derived from that set (see ``can_edit``) rather than
    stored. Joint ownership is a plain set — no shares or percentages.

    Abstract: parcels and buildings are two distinct concepts for the player,
    not one self-parenting "real estate" model (see #196).
    """

    name = models.CharField(max_length=200)
    notes = models.TextField(blank=True, default="")
    # Never filtered by Character.is_active: a character's death must not
    # silently lock the co-owners out of a shared parcel/building.
    owners = models.ManyToManyField(Character, related_name="%(class)ss")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["name"]

    def __str__(self):
        return self.name

    def editors(self) -> set:
        """The users who may change this parcel/building: the owning characters' players."""
        return {owner.user for owner in self.owners.all()}

    def can_edit(self, user) -> bool:
        """Whether `user` plays one of the owning characters."""
        return getattr(user, "is_authenticated", False) and user in self.editors()


class Parcel(RealEstate):
    """A piece of land. Buildings may stand on it (``Building.parcel``)."""

    kind = "parcel"


class Building(RealEstate):
    """A structure, optionally standing on a parcel.

    Not a special kind of Item: a building is not carried, weighed, or
    stacked, and routing it through ``Item.container`` would entangle real
    estate with encumbrance for good.
    """

    kind = "building"
    parcel = models.ForeignKey(
        Parcel,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="buildings",
    )


class Room(models.Model):
    """A room of a building: the lasting identity behind a design's room shapes (#197).

    A room shape in a design document carries this row's pk as its id. Items
    are left in rooms, and where an item is left is not versioned while the
    design is, so a room's identity has to live outside any one version:
    moving its walls, or a later version leaving it out, must not change
    which room an item is in. Kept as its own table, rather than an id known
    only to documents, so that Item.location_room is a foreign key the
    database checks. The name is the one most recently committed; each
    version keeps the name it was committed with.
    """

    kind = "room"
    building = models.ForeignKey(
        Building, on_delete=models.CASCADE, related_name="rooms"
    )
    name = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name


class Design(models.Model):
    """A named line of work on a building's design: a branch, in git terms (#197).

    `head` is the newest version on the line. Versions belong to the building
    rather than to one design, so a design may start from any version (an
    east wing drawn onto the building as built), and moving `head` back to an
    ancestor then committing forks the tree with no branch operation at all.
    """

    building = models.ForeignKey(
        Building, on_delete=models.CASCADE, related_name="designs"
    )
    name = models.CharField(max_length=200)
    head = models.ForeignKey(
        "DesignVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["building", "name"], name="uniq_design_building_name"
            )
        ]

    def __str__(self):
        return self.name


class DesignVersion(models.Model):
    """One committed state of a building's design, immutable like a git commit (#197).

    Holds the whole document (see characters.design_document), never a
    delta: documents are small, and deltas buy only replay bugs. `parent` is
    the version it was edited from, so two players committing from the same
    parent make siblings rather than one overwriting the other. `built_at`
    records when this version was built, and is the one field that may
    change once the version is saved.
    """

    building = models.ForeignKey(
        Building, on_delete=models.CASCADE, related_name="design_versions"
    )
    parent = models.ForeignKey(
        "self",
        # RESTRICT, not PROTECT: a parent cannot be deleted from under its
        # children, but deleting the building may still take the whole tree.
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="children",
    )
    # The design it was committed on, for the history; not what it belongs to.
    design = models.ForeignKey(
        Design,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="versions",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="design_versions",
    )
    message = models.CharField(max_length=500, blank=True, default="")
    schema_version = models.PositiveSmallIntegerField()
    document = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    built_at = models.DateTimeField(null=True, blank=True)

    MUTABLE_FIELDS = frozenset({"built_at"})

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.building.name} version {self.pk}"

    def save(self, *args, **kwargs):
        """Refuse to change a saved version, apart from its `built_at` stamp."""
        if not self._state.adding:
            update_fields = kwargs.get("update_fields")
            if update_fields is None or not set(update_fields) <= self.MUTABLE_FIELDS:
                raise ValueError(
                    "A design version cannot be changed; only built_at may be set."
                )
        super().save(*args, **kwargs)

    def read_document(self) -> dict:
        """The document, brought up to the current schema."""
        from .design_document import upgrade

        return upgrade(self.document, self.schema_version)


class DesignDraft(models.Model):
    """One player's uncommitted work on a design, autosaved by the editor (#197).

    A single mutable row per design and user, outside the version tree: it is
    there so that a closed tab or a crash loses nothing. `base_version` is the
    version the work started from, which becomes the parent on commit. Its
    document is not checked, since work in progress may be half drawn.
    """

    design = models.ForeignKey(Design, on_delete=models.CASCADE, related_name="drafts")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="design_drafts",
    )
    base_version = models.ForeignKey(
        DesignVersion,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    schema_version = models.PositiveSmallIntegerField()
    document = models.JSONField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["design", "user"], name="uniq_design_draft_design_user"
            )
        ]

    def __str__(self):
        return f"{self.user} draft of {self.design}"

    def read_document(self) -> dict:
        """The document, brought up to the current schema."""
        from .design_document import upgrade

        return upgrade(self.document, self.schema_version)


class SageChosenField(models.Model):
    """One sage field the character has chosen.

    A character chooses a field at first level and picks up more as they
    advance, sometimes from outside their class's fields, so the choices are
    rows rather than a single column on Character.
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="chosen_fields"
    )
    field = models.CharField(max_length=200)

    class Meta:
        unique_together = ("character", "field")
        ordering = ["field"]
        verbose_name_plural = "Sage chosen fields"

    def __str__(self):
        return self.field


class SageStudyPoints(models.Model):
    """Knowledge point total for one study on a character."""

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="sage_studies"
    )
    study = models.CharField(max_length=200)
    points = models.IntegerField(default=0, validators=[MinValueValidator(0)])
    hidden = models.BooleanField(default=False)
    # A study the character has deliberately chosen, as opposed to one they
    # merely have points in. Independent of SageChosenField: a chosen study
    # need not sit in a chosen field, and a chosen field need not have one.
    chosen = models.BooleanField(default=False)

    class Meta:
        unique_together = ("character", "study")
        ordering = ["study"]
        verbose_name_plural = "Sage study points"

    def __str__(self):
        return f"{self.study}: {self.points} pts"


class SageConcentration(models.Model):
    """Points committed to one named bucket within a study.

    A few studies (see ``sage.concentration_spec``) do not hold their points as
    one pool: the points are aimed at a period of history, an outer plane, a
    locus, and knowledge of one does nothing for the others. The parent study's
    ``points`` stays the character's overall total, so the difference between it
    and the sum of these rows is what they have yet to commit.

    Only ``mode == "bucket"`` studies use this model. Athletics-style studies,
    whose buckets are standalone sage abilities in their own right, store them
    as ``SageAbilityPoints`` instead.
    """

    study = models.ForeignKey(
        SageStudyPoints, on_delete=models.CASCADE, related_name="concentrations"
    )
    name = models.CharField(max_length=200)
    # Ignored where the study's points rule is "mirrored": those buckets hold
    # the study's whole total, so there is nothing per-bucket to store.
    points = models.IntegerField(default=0, validators=[MinValueValidator(0)])
    # A bucket the study confers rather than one the player chose — Law &
    # Policy's theological law. It does not count against the study's cap on
    # chosen buckets, and the sheet marks it so the two read differently.
    granted = models.BooleanField(default=False)
    hidden = models.BooleanField(default=False)

    class Meta:
        unique_together = ("study", "name")
        # Granted buckets first: a conferred subject reads as part of the study
        # rather than as one more of the player's picks.
        ordering = ["-granted", "name"]
        verbose_name_plural = "Sage concentrations"

    def __str__(self):
        return f"{self.name}: {self.points} pts"


class InventionMaintenance(models.Model):
    """Maintenance points one study row puts toward one built invention.

    A Steam & Gasgear character's daily pool of maintenance points equals her
    knowledge points in the study, and each built device costs a fixed number
    of them per day to stay operational (``sage.steam_gasgear_inventions`` is
    the price list). Which devices exist is not stored here: a built invention
    is an inventory ``Item`` carrying ``props["invention"]``, because "built"
    is a fact about the item — its builder may not be a character Zingor knows
    of at all — and a character may own any number of devices, copies included.

    A row holds a free amount from zero up to the device's cost, never a
    checkbox: an allocation can deliberately fall short, with a hired
    assistant supplying the remainder. The sheet reports how the rows' total
    compares with the pool — under, met, or over (the overage being what
    assistants must cover) — rather than enforcing it. Zingor has no notion
    of game time, so nothing resets these day to day.
    """

    study = models.ForeignKey(
        SageStudyPoints, on_delete=models.CASCADE, related_name="maintenance"
    )
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="maintenance")
    points = models.IntegerField(default=0, validators=[MinValueValidator(0)])

    class Meta:
        unique_together = ("study", "item")
        verbose_name_plural = "Invention maintenance"

    def __str__(self):
        return f"{self.item.name}: {self.points} mp"


class SageAbilityPoints(models.Model):
    """Knowledge point total for one standalone sage ability on a character.

    Unlike a study, a standalone ability is not tied to the static sage
    catalogue: characters gain individual abilities from assorted sources, so
    the name is freetext.
    """

    character = models.ForeignKey(
        Character, on_delete=models.CASCADE, related_name="sage_abilities"
    )
    ability = models.CharField(max_length=200)
    source = models.CharField(max_length=100, blank=True, default="")
    # Set when this ability is one study's concentration — Athletics counts each
    # of its disciplines a sage ability, so the row is listed both under the
    # study and among the standalone abilities. Held as the study's name rather
    # than a foreign key so it survives the replace-all a wiki sync does to the
    # ability rows, exactly as the study's own name does.
    study = models.CharField(max_length=200, blank=True, default="")
    points = models.IntegerField(default=0, validators=[MinValueValidator(0)])
    hidden = models.BooleanField(default=False)

    class Meta:
        unique_together = ("character", "ability")
        ordering = ["ability"]
        verbose_name_plural = "Sage ability points"

    def __str__(self):
        return f"{self.ability}: {self.points} pts"


class Market(models.Model):
    """A town whose trade table has been imported (#9).

    Prices differ by town: the same catalogue of goods is priced separately
    for Budapest, Miskolc and Sopron.
    """

    name = models.CharField(max_length=100, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def latest_price_list(self):
        """The most recent import for this market, or None before the first."""
        return self.price_lists.first()


class Vendor(models.Model):
    """A seller in the trade table: the key the sheet sorts by ("abattoir")
    and the title it shows over that vendor's block ("Abbatoir")."""

    name = models.CharField(max_length=100, unique=True)
    title = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.title or self.name


class TradeGood(models.Model):
    """One line of the trade table, shared by every market and import.

    Identified by vendor, name, description and weight together. The sheet
    repeats (vendor, item) for goods that differ only in description (two
    sizes of window frame) and for goods that differ only in weight (a
    calfskin by the piece and as a whole hide), so all four are the key. A
    later spreadsheet that corrects a weight therefore starts a new good;
    the importer, not the database, guarantees uniqueness where the weight
    is NULL, since SQL treats NULLs as distinct.
    """

    vendor = models.ForeignKey(Vendor, on_delete=models.CASCADE, related_name="goods")
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    weight = PintField(null=True, blank=True)

    class Meta:
        ordering = ["vendor__name", "name", "description"]
        constraints = [
            models.UniqueConstraint(
                fields=["vendor", "name", "description", "weight"],
                name="uniq_trade_good_vendor_name_description_weight",
            )
        ]

    def __str__(self):
        return f"{self.vendor.name}: {self.name}"

    @property
    def key(self) -> tuple[str, str, str, str]:
        """The identity the importer matches sheet rows on (see characters.trade)."""
        return (
            self.vendor.name,
            self.name,
            self.description,
            "" if self.weight is None else str(self.weight),
        )

    def current_price(self, market):
        """This good's price in `market`'s latest list, or None if unpriced there."""
        price_list = market.latest_price_list()
        if price_list is None:
            return None
        return self.prices.filter(price_list=price_list).first()


class PriceList(models.Model):
    """One import of a market's trade table.

    Every import is kept, so how a town's prices moved between spreadsheets
    stays visible; the newest is the market's current list.
    """

    market = models.ForeignKey(
        Market, on_delete=models.CASCADE, related_name="price_lists"
    )
    imported_at = models.DateTimeField(auto_now_add=True)
    # The workbook file name, for tracing a price back to its spreadsheet.
    source = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["-imported_at", "-pk"]

    def __str__(self):
        return f"{self.market.name} prices of {self.imported_at:%Y-%m-%d}"


class Price(models.Model):
    """What one good costs in one price list.

    `amount` is the sheet's value as it stands, a long fraction of a coin;
    what a buyer is charged is derived from it by the rounding in
    characters.trade (see `listed` and `cost`).
    """

    COIN_CHOICES = [("gp", "gp"), ("sp", "sp"), ("cp", "cp")]

    price_list = models.ForeignKey(
        PriceList, on_delete=models.CASCADE, related_name="prices"
    )
    good = models.ForeignKey(TradeGood, on_delete=models.CASCADE, related_name="prices")
    amount = models.DecimalField(max_digits=24, decimal_places=12)
    coin = models.CharField(max_length=2, choices=COIN_CHOICES)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["price_list", "good"], name="uniq_price_list_good"
            )
        ]

    def __str__(self):
        return f"{self.good}: {self.listed:~}"

    @property
    def unit(self):
        """The coin as a pint unit, for building money Quantities."""
        return getattr(u, self.coin)

    @property
    def listed(self):
        """The price as the table shows it, to the nearest quarter coin."""
        from .trade import listed_price

        return listed_price(self.amount) * self.unit

    def cost(self, quantity: int = 1):
        """Whole coins charged for `quantity` of this good."""
        from .trade import purchase_cost

        return purchase_cost(self.amount, quantity) * self.unit


class BuildingMaterial(models.Model):
    """A catalogue entry a building design's shapes are made of (#197).

    Carries no price: it names the trade good that supplies it and how many
    of its own BOM units one of that good covers (`units_per_good`), so a
    limestone wall sold as a 6 ft × 8 ft section is 48 ft² per good. Design
    documents refer to a material by `key`, which must therefore never change
    once a version uses it. Seeded by characters.building_materials.
    """

    WALL = "wall"
    FLOOR = "floor"
    ROOF = "roof"
    SOLID = "solid"
    OPENING = "opening"
    STAIR = "stair"
    USAGE_CHOICES = [
        (WALL, "wall"),
        (FLOOR, "floor or ceiling"),
        (ROOF, "roof"),
        (SOLID, "solid volume"),
        (OPENING, "door or window"),
        (STAIR, "stair"),
    ]
    CUBIC_FEET = "cuft"
    SQUARE_FEET = "sqft"
    EACH = "each"
    UNIT_CHOICES = [(CUBIC_FEET, "ft³"), (SQUARE_FEET, "ft²"), (EACH, "each")]

    key = models.SlugField(max_length=60, unique=True)
    name = models.CharField(max_length=100)
    usage = models.CharField(max_length=10, choices=USAGE_CHOICES)
    unit = models.CharField(max_length=4, choices=UNIT_CHOICES)
    good = models.ForeignKey(
        TradeGood, on_delete=models.PROTECT, related_name="building_materials"
    )
    units_per_good = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        validators=[MinValueValidator(Decimal("0.000001"))],
    )
    # How units_per_good was read off the sheet, for whoever checks it.
    basis = models.TextField(blank=True, default="")
    # Sizes in feet the sheet states for the good, offered as editor defaults.
    nominal_thickness = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True
    )
    nominal_width = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True
    )
    nominal_height = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True
    )

    class Meta:
        ordering = ["usage", "name"]

    def __str__(self):
        return self.name
