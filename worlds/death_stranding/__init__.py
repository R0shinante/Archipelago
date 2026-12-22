from typing import Any

from BaseClasses import Item, ItemClassification, LocationProgressType, Region, Tutorial
from worlds.AutoWorld import WebWorld, World
from worlds.LauncherComponents import Component, Type, components, launch_subprocess

from .data import BASE_ID, EPISODE_TITLES, EPISODES, EXTRA_FILLER_ITEMS, EXTRA_FILLER2_ITEMS, EXTRA_FILLER3_ITEMS, EXTRA_FILLER4_ITEMS, EXTRA_TRAP_ITEMS, FILLER_ITEMS, OPTIONAL_ORDERS, TRAP_ITEMS, USEFUL_ITEMS
from .items import DeathStrandingItem, item_name_to_id, item_table
from .locations import (DeathStrandingLocation, likes_location_name, likes_location_table, location_name_to_id, location_table,
                        order_progress_location_name, order_progress_location_table, standard_order_location_name,
                        standard_order_location_table, bot_order_location_name, bot_order_location_table)
from .options import DeathStrandingOptions


def _launch_client(*args: str) -> None:
    from .client import launch
    launch_subprocess(launch, name="DeathStrandingClient", args=args)


components.append(Component("Death Stranding Client", func=_launch_client,
                            component_type=Type.CLIENT, game_name="Death Stranding"))


class DeathStrandingWeb(WebWorld):
    theme = "partyTime"
    tutorials = [Tutorial(
        "Guide de configuration",
        "Comment configurer Death Stranding Director's Cut (PC) avec Archipelago.",
        "Français",
        "setup_fr.md",
        "setup/fr",
        ["Roshinante"],
    ), Tutorial(
        "Setup guide",
        "How to set up Death Stranding Director's Cut (PC) with Archipelago.",
        "English",
        "setup_en.md",
        "setup/en",
        ["Roshinante"],
    )]


class DeathStrandingWorld(World):
    """
    Death Stranding: deliver packages across a devastated America and reconnect it.
    Every main order is a check. The "Episode N Access" items only shape the generation logic (and, with episode_gating, hold back the checks):
    the game itself is not locked, you can progress through the story without having received them.
    """
    game = "Death Stranding"
    web = DeathStrandingWeb()
    options_dataclass = DeathStrandingOptions
    options: DeathStrandingOptions

    item_name_to_id = item_name_to_id
    location_name_to_id = location_name_to_id
    # groupes utilisables dans le YAML (local_items, non_local_items, priority_locations, exclude_locations...)
    item_name_groups = {
        "Episode Access": {f"Episode {e} Access" for e in EPISODES if e != 0},
        "Traps": {*TRAP_ITEMS, *EXTRA_TRAP_ITEMS},
        "Materials": {"Resins", "Metals", "Ceramics", "Chemicals", "Special Alloys"},
        "Equipment": set(USEFUL_ITEMS),
    }
    location_name_groups = {
        "Main Orders": set(location_table),
        "Likes Milestones": set(likes_location_table),
        "Order Progress": set(order_progress_location_table),
        "Standard Orders": set(standard_order_location_table),
        "Bot Orders": set(bot_order_location_table),
    }

    def create_item(self, name: str) -> Item:
        code, cls = item_table[name]
        return DeathStrandingItem(name, cls, code, self.player)

    def generate_early(self) -> None:
        n = self.options.starting_episodes.value
        self.goal_episode = 14 if self.options.goal == 0 else 12
        # seuls les épisodes jusqu'à l'objectif existent dans la partie : sinon (objectif épisode 12) un tirage sur 13 ou 14 serait perdu
        candidates = [f"Episode {e} Access" for e in sorted(EPISODES) if 0 < e <= self.goal_episode]
        self.random.shuffle(candidates)
        self.starting_items = candidates[:n]

    def create_regions(self) -> None:
        menu = Region("Menu", self.player, self.multiworld)
        self.multiworld.regions.append(menu)
        previous = menu
        for ep in sorted(EPISODES):
            if ep > self.goal_episode:
                break
            region = Region(EPISODE_TITLES[ep], self.player, self.multiworld)
            for loc_name in EPISODES[ep]:
                code, _ = location_table[loc_name]
                location = DeathStrandingLocation(self.player, loc_name, code, region)
                if code - BASE_ID in OPTIONAL_ORDERS:        # commande optionnelle (pizza) : jamais d'objet de progression dessus
                    location.progress_type = LocationProgressType.EXCLUDED
                region.locations.append(location)
            self.multiworld.regions.append(region)
            if ep == 0:
                previous.connect(region, "Debut -> Prologue")
            elif self.options.episode_gating.value == 2:      # mode independent : chaque episode ne depend que de son propre objet
                menu.connect(
                    region, f"Menu -> Episode {ep}",
                    lambda state, n=f"Episode {ep} Access": state.has(n, self.player),
                )
            else:
                item_name = f"Episode {ep} Access"
                previous.connect(
                    region, f"Episode {ep - 1} -> Episode {ep}",
                    lambda state, n=item_name: state.has(n, self.player),
                )
            previous = region
        if self.options.likes_checks.value > 0:
            likes_region = Region("Likes", self.player, self.multiworld)
            for n in range(1, self.options.likes_checks.value + 1):
                name = likes_location_name(n)
                likes_region.locations.append(DeathStrandingLocation(self.player, name, likes_location_table[name], likes_region))
            self.multiworld.regions.append(likes_region)
            menu.connect(likes_region, "Menu -> Likes")
        if self.options.order_checks.value > 0:
            order_region = Region("Order Progress", self.player, self.multiworld)
            for n in range(1, self.options.order_checks.value + 1):
                name = order_progress_location_name(n)
                order_region.locations.append(DeathStrandingLocation(self.player, name, order_progress_location_table[name], order_region))
            self.multiworld.regions.append(order_region)
            menu.connect(order_region, "Menu -> Order Progress")
        if self.options.standard_checks.value > 0:
            standard_region = Region("Standard Orders", self.player, self.multiworld)
            for n in range(1, self.options.standard_checks.value + 1):
                name = standard_order_location_name(n)
                standard_region.locations.append(DeathStrandingLocation(self.player, name, standard_order_location_table[name], standard_region))
            self.multiworld.regions.append(standard_region)
            menu.connect(standard_region, "Menu -> Standard Orders")
        if self.options.bot_checks.value > 0:
            region = Region("Bot Orders", self.player, self.multiworld)
            for n in range(1, self.options.bot_checks.value + 1):
                name = bot_order_location_name(n)
                region.locations.append(DeathStrandingLocation(self.player, name, bot_order_location_table[name], region))
            self.multiworld.regions.append(region)
            menu.connect(region, "Menu -> Bot Orders")
        # Événement de victoire
        victory = DeathStrandingLocation(self.player, "Victory", None, previous)
        victory.place_locked_item(DeathStrandingItem("Victory", ItemClassification.progression, None, self.player))
        previous.locations.append(victory)
        self.multiworld.completion_condition[self.player] = lambda state: state.has("Victory", self.player)

    def create_items(self) -> None:
        pool: list[Item] = []
        for ep in sorted(EPISODES):
            if ep == 0 or ep > self.goal_episode:
                continue
            name = f"Episode {ep} Access"
            if name in self.starting_items:
                self.multiworld.push_precollected(self.create_item(name))
            else:
                pool.append(self.create_item(name))

        total_locations = len([l for l in self.multiworld.get_unfilled_locations(self.player)])
        remaining = total_locations - len(pool)

        for name, qty in USEFUL_ITEMS.items():
            for _ in range(qty):
                if remaining <= 0:
                    break
                pool.append(self.create_item(name))
                remaining -= 1

        filler_names = [n for d in (FILLER_ITEMS, EXTRA_FILLER_ITEMS, EXTRA_FILLER2_ITEMS, EXTRA_FILLER3_ITEMS, EXTRA_FILLER4_ITEMS) for n, q in d.items() for _ in range(q)]
        trap_names = [n for d in (TRAP_ITEMS, EXTRA_TRAP_ITEMS) for n, q in d.items() for _ in range(q)]
        trap_count = int(remaining * self.options.trap_percentage.value / 100)
        for _ in range(max(remaining, 0)):
            if trap_count > 0:
                pool.append(self.create_item(self.random.choice(trap_names)))
                trap_count -= 1
            else:
                pool.append(self.create_item(self.random.choice(filler_names)))

        self.multiworld.itempool += pool

    def get_filler_item_name(self) -> str:
        return self.random.choice(list(FILLER_ITEMS))

    def fill_slot_data(self) -> dict[str, Any]:
        return {
            "goal_episode": self.goal_episode,
            "episode_gating": bool(self.options.episode_gating.value),
            "episode_gating_mode": ("off", "sequential", "independent")[self.options.episode_gating.value],
            "starting_items": list(self.starting_items),
            "death_link": bool(self.options.death_link.value),
            "likes_checks": self.options.likes_checks.value,
            "likes_step": self.options.likes_step.value,
            "order_checks": self.options.order_checks.value,
            "order_step": self.options.order_step.value,
            "standard_checks": self.options.standard_checks.value,
            "standard_step": self.options.standard_step.value,
            "bot_checks": self.options.bot_checks.value,
            "bot_step": self.options.bot_step.value,
            "location_to_episode": {str(code): ep for code, ep in
                                    (location_table[n] for n in location_table)},
        }
