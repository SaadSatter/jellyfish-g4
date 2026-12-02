from math import cos, sin, hypot, floor, ceil, tau, atan2
from itertools import combinations

from core.action import Action
from core.constants import OCEAN_SIZE, ZONE_RADIUS
from core.depth import Depth
from core.player import Player
from core.seasons import Season
from core.snapshot import JellyfishSnapshot

_CELL = OCEAN_SIZE / 256
_RADIUS = ZONE_RADIUS / _CELL


_FOOD = 2
_BREEDING = 4
_PREDATOR = 6


_DEPTHS = tuple(Depth)
_SEARCH_DEPTHS = (
    Depth.SURFACE,
    Depth.SHALLOW,
    Depth.MEDIUM,
)

# More precision for faster currents.
_BITS = (6, 4, 3, 3)
_SHIFTS = (0, 6, 10, 13)

# The three-byte map uses the low 12 bits for headings and the high
# 12 bits for the feeding center.
_COMPACT_HEADING_MASK = 0xFFF
_COMPACT_HEADING_SECTORS = (12, 8, 6, 4)
_COMPACT_AXIS_MASK = 0x3F
_COMPACT_GRID = 2  # Standard cells per step.

# Navigation parameters.
_MAX_ROUTE = 200
_ALIGNED_THRESHOLD = 30
_HOLD_HORIZON = 16


# =========================================================
# Geometry and memory utilities
# =========================================================


def _wrap(x):
    return (x + 128) % 256 - 128


def _distance_sq(a, b):
    return _wrap(a[0] - b[0]) ** 2 + _wrap(a[1] - b[1]) ** 2


def _distance(a, b):
    return _distance_sq(a, b) ** 0.5


def _read_u16(memory, offset):
    return memory[offset] | (memory[offset + 1] << 8)


def _write_u16(memory, offset, value):
    value = int(value) & 65535
    memory[offset] = value & 255
    memory[offset + 1] = value >> 8


def _heading_code(degrees, sectors):
    """Return the nearest direction code in the range 1 through sectors."""
    return round(degrees * sectors / 360) % sectors + 1


def _current_velocity(depth, angle):
    speed = depth.speed / _CELL
    return speed * sin(angle), -speed * cos(angle)


def _site_available(memory, offset):
    if len(memory) == 3:
        return offset == _FOOD

    return len(memory) >= offset + 2


def _high_site_offset(offset):
    return 16 + ((offset - 2) // 2) * 4


def _read_site(memory, offset):
    if not _site_available(memory, offset):
        return None

    if len(memory) == 3:
        packed = _read_u16(memory, 1) >> 4
        if packed == 0:
            return None

        x = (packed & _COMPACT_AXIS_MASK) - 32
        y = (packed >> 6) - 32
        return x * _COMPACT_GRID, y * _COMPACT_GRID

    if len(memory) >= 28:
        base = _high_site_offset(offset)
        x = _read_u16(memory, base)
        y = _read_u16(memory, base + 2)

        if x == 0 and y == 0:
            return None

        return x / 256 - 128, y / 256 - 128

    x, y = memory[offset], memory[offset + 1]

    if x == 0 and y == 0:
        return None

    return x - 128, y - 128


def _write_site(memory, offset, point):
    if not _site_available(memory, offset):
        return

    x, y = point

    if len(memory) == 3:
        xb = round(x / _COMPACT_GRID) + 32
        yb = round(y / _COMPACT_GRID) + 32
        # zero marks unknown center
        if not (0 <= xb <= _COMPACT_AXIS_MASK and 0 <= yb <= _COMPACT_AXIS_MASK):
            _forget_site(memory, offset)
            return

        packed = xb | (yb << 6)
        heading_bits = memory[1] & 0xF
        _write_u16(memory, 1, (packed << 4) | heading_bits)
        return

    # Standard compressed representation.
    xb = (128 + round(x)) % 256
    yb = (128 + round(y)) % 256

    if xb == 0 and yb == 0:
        xb = 1

    memory[offset] = xb
    memory[offset + 1] = yb

    # Higher precision when additional memory is available.
    if len(memory) >= 28:
        base = _high_site_offset(offset)

        xh = round((x + 128) * 256) % 65536
        yh = round((y + 128) * 256) % 65536

        if xh == 0 and yh == 0:
            xh = 1

        _write_u16(memory, base, xh)
        _write_u16(memory, base + 2, yh)


def _forget_site(memory, offset):
    if not _site_available(memory, offset):
        return

    if len(memory) == 3:
        memory[1] &= 0xF
        memory[2] = 0
        return

    memory[offset] = 0
    memory[offset + 1] = 0

    if len(memory) >= 28:
        base = _high_site_offset(offset)

        for i in range(4):
            memory[base + i] = 0


# =========================================================
# Player
# =========================================================


class Player4(Player):
    """Memory-adaptive, lifecycle-aware jellyfish strategy."""

    # -----------------------------------------------------
    # 1. Current estimation
    # -----------------------------------------------------

    def _observe_currents(self, s):
        memory = s.memory
        packed = _read_u16(memory, 0)

        index = int(s.depth)
        bits = _BITS[index]
        shift = _SHIFTS[index]

        # Reserve zero for an undiscovered direction.
        sectors = (1 << bits) - 1

        heading = _heading_code(s.heading, sectors)

        mask = ((1 << bits) - 1) << shift

        packed = (packed & ~mask) | (heading << shift)

        _write_u16(memory, 0, packed)

        # Optional high-precision heading representation.
        if len(memory) >= 16:
            precise = _heading_code(s.heading, 65535)

            _write_u16(memory, 8 + index * 2, precise)

        currents = {}

        for depth in _DEPTHS:
            i = int(depth)

            bits = _BITS[i]
            sectors = (1 << bits) - 1

            value = (packed >> _SHIFTS[i]) & sectors

            if value == 0:
                continue

            angle = tau * (value - 1) / sectors

            if len(memory) >= 16:
                precise = _read_u16(memory, 8 + i * 2)

                if precise:
                    angle = tau * (precise - 1) / 65535

            currents[depth] = _current_velocity(depth, angle)

        # The current depth's velocity is directly observable.
        currents[s.depth] = (
            s.velocity[0] / _CELL,
            s.velocity[1] / _CELL,
        )

        return currents

    @staticmethod
    def _current_geometry(currents):
        """Determine alignment and approximate station-keeping ability."""

        if len(currents) < 4:
            return False, False, (0.0, 0.0)

        angles = sorted(atan2(vy, vx) % tau for vx, vy in currents.values())

        gaps = [angles[i + 1] - angles[i] for i in range(len(angles) - 1)]

        gaps.append(angles[0] + tau - angles[-1])

        largest_gap = max(gaps)
        spread = tau - largest_gap

        aligned = spread <= _ALIGNED_THRESHOLD * tau / 360

        # The origin lies in the convex hull of the
        # velocity vectors if no angular gap exceeds 180°.
        station_keeping = largest_gap <= tau / 2 + 1e-9

        # Average normalized current direction.
        ux, uy = 0.0, 0.0

        for vx, vy in currents.values():
            length = hypot(vx, vy)

            if length:
                ux += vx / length
                uy += vy / length

        length = hypot(ux, uy)

        if length:
            ux /= length
            uy /= length

        return aligned, station_keeping, (ux, uy)

    # -----------------------------------------------------
    # 2. Relative map and continuous correction
    # -----------------------------------------------------

    @staticmethod
    def _correct_site(point, inside, vx, vy):
        x, y = point
        distance = hypot(x, y)

        if inside and distance > _RADIUS:
            scale = 0.97 * _RADIUS / distance
            return x * scale, y * scale

        if not inside and distance < _RADIUS:
            if distance < 1:
                x, y = -vx, -vy
                distance = hypot(x, y)

                if distance == 0:
                    x, y, distance = 1, 0, 1

            scale = 1.03 * _RADIUS / distance

            return x * scale, y * scale

        return point

    def _update_map(self, s, target):
        first_turn = s.age_days == 0 or (
            s.age_days == 1 and (s.birth_year, s.birth_day_of_year) != (1, 1)
        )

        vx, vy = (0.0, 0.0) if first_turn else s.velocity

        vx /= _CELL
        vy /= _CELL

        # Stochastic rounding prevents systematic drift.
        scale = 256 if len(s.memory) >= 28 else 1
        if len(s.memory) == 3:
            scale = 1 / _COMPACT_GRID

        step_x = floor(vx * scale + self.rng.random()) / scale

        step_y = floor(vy * scale + self.rng.random()) / scale

        for offset, inside in (
            (_FOOD, s.in_feeding_zone),
            (_BREEDING, s.in_breeding_zone),
            (_PREDATOR, s.in_predator_zone),
        ):
            if not _site_available(s.memory, offset):
                continue

            old = _read_site(s.memory, offset)

            if old is None:
                if inside:
                    speed = hypot(vx, vy)

                    inset = (0.4 if offset == _PREDATOR else 0.25) * _RADIUS

                    point = (
                        (vx * inset / speed, vy * inset / speed) if speed else (0, 0)
                    )

                    _write_site(s.memory, offset, point)

                continue

            if first_turn:
                continue

            x = _wrap(old[0] - step_x)
            y = _wrap(old[1] - step_y)

            distance = hypot(x, y)

            # Forget clearly inaccurate active destinations.
            if (
                not inside
                and offset in (target, _PREDATOR)
                and distance < 0.08 * _RADIUS
            ):
                _forget_site(s.memory, offset)
                continue

            # Re-anchor useful locations when a safe patch
            # is encountered near their estimated boundary.
            if (
                inside
                and offset != _PREDATOR
                and not s.in_predator_zone
                and distance > 0.8 * _RADIUS
            ):
                x *= 0.25
                y *= 0.25

            point = self._correct_site((x, y), inside, vx, vy)

            _write_site(s.memory, offset, point)

    # -----------------------------------------------------
    # 3. Seasonal deadlines and lifecycle state
    # -----------------------------------------------------

    @staticmethod
    def _day(s):
        day = getattr(s, "day_of_year", None)

        if day is None:
            day = s.birth_day_of_year + s.age_days

        return (int(day) - 1) % 360 + 1

    @staticmethod
    def _remaining_life(s):
        # Only use lifespan information if the snapshot
        # actually exposes a lifespan measured in days.
        lifespan = getattr(s, "lifespan_days", None)

        if lifespan is None:
            lifespan = getattr(s, "max_age_days", None)

        if lifespan is None:
            return None

        return max(0, lifespan - s.age_days)

    def _season_window(self, s, target):
        """Days until useful season and desired occupancy."""

        day = self._day(s)

        if target == _FOOD:
            if day < 91:
                return 91 - day, 24

            if day <= 180:
                return 0, min(24, 181 - day)

            # Next year's summer.
            return 451 - day, 24

        if day < 271:
            return 271 - day, max(1, min(12, s.reproduction_capacity))

        return 0, max(
            1,
            min(s.reproduction_capacity, 361 - day),
        )

    def _risk_weight(self, s, target):
        """Value of survival relative to immediate progress."""

        day = self._day(s)
        weight = 160.0

        if target == _BREEDING:
            if s.season == Season.WINTER:
                days_left = 361 - day

                if days_left <= 15:
                    weight *= 0.3
                elif days_left <= 30:
                    weight *= 0.6

        elif s.season == Season.SUMMER:
            if 181 - day <= 20:
                weight *= 0.75

        remaining = self._remaining_life(s)

        # An old, fertile jellyfish has less future
        # reproductive value to lose by taking a risk.
        if remaining is not None:
            if remaining <= 45 and s.reproduction_capacity > 0:
                weight *= 0.35

        return weight

    def _choose_target(self, s, currents, danger):
        capacity = s.reproduction_capacity

        if s.season in (Season.FALL, Season.WINTER):
            return _BREEDING if capacity > 0 else _FOOD

        # Usually feed throughout summer. Consider leaving
        # early only if a known migration is unusually long.
        if (
            s.season == Season.SUMMER
            and capacity > 0
            and self._day(s) >= 140
            and len(currents) == 4
        ):
            breeding = _read_site(s.memory, _BREEDING)

            if breeding is not None:
                goal = self._safe_goal(breeding, danger)

                eta = self._estimate_eta(goal, currents)

                days_to_winter_end = 361 - self._day(s)

                if eta != float("inf") and eta + capacity + 12 >= days_to_winter_end:
                    return _BREEDING

        return _FOOD

    # -----------------------------------------------------
    # 4. Predator avoidance
    # -----------------------------------------------------

    @staticmethod
    def _clearance(danger, point):
        if danger is None:
            return float("inf")

        return _distance(danger, point) - _RADIUS

    def _risk(self, danger, point):
        """Soft danger penalty for immediate movement."""

        if danger is None:
            return 0.0

        return 4 * max(
            0.0,
            (1.05 * _RADIUS) ** 2 - _distance_sq(danger, point),
        )

    def _safe_goal(self, center, danger, upstream=None):
        """Choose a useful interior point away from predators."""

        gx, gy = center

        # In aligned currents, entering upstream extends
        # the possible time spent traversing the zone.
        if upstream is not None:
            ux, uy = upstream

            gx = _wrap(gx - 0.55 * _RADIUS * ux)
            gy = _wrap(gy - 0.55 * _RADIUS * uy)

        if danger is not None:
            dx = _wrap(gx - danger[0])
            dy = _wrap(gy - danger[1])

            separation = hypot(dx, dy)

            if separation == 0:
                dx, dy = -danger[0], -danger[1]
                separation = hypot(dx, dy)

                if separation == 0:
                    dx, dy, separation = 1, 0, 1

            shift = min(
                0.65 * _RADIUS,
                max(0, 1.5 * _RADIUS - separation),
            )

            gx = _wrap(gx + shift * dx / separation)
            gy = _wrap(gy + shift * dy / separation)

        # Keep the selected goal inside the estimated
        # useful zone, even after multiple adjustments.
        dx = _wrap(gx - center[0])
        dy = _wrap(gy - center[1])

        distance = hypot(dx, dy)

        if distance > 0.85 * _RADIUS:
            scale = 0.85 * _RADIUS / distance

            gx = _wrap(center[0] + scale * dx)
            gy = _wrap(center[1] + scale * dy)

        return gx, gy

    @staticmethod
    def _detours(goal, danger):
        """Generate waypoints on both sides of an obstacle."""

        if danger is None:
            return ()

        gx, gy = goal
        length_sq = gx * gx + gy * gy

        if length_sq == 0:
            return ()

        px = gx / 2 + _wrap(danger[0] - gx / 2)
        py = gy / 2 + _wrap(danger[1] - gy / 2)

        projection = (px * gx + py * gy) / length_sq

        if not 0 < projection < 1:
            return ()

        distance = hypot(
            px - projection * gx,
            py - projection * gy,
        )

        if distance >= 1.15 * _RADIUS:
            return ()

        length = hypot(gx, gy)
        nx, ny = -gy / length, gx / length

        offset = 1.4 * _RADIUS

        return (
            (
                _wrap(px + offset * nx),
                _wrap(py + offset * ny),
            ),
            (
                _wrap(px - offset * nx),
                _wrap(py - offset * ny),
            ),
        )

    def _escape(self, currents, danger):
        if danger is None or not currents:
            return Depth.SURFACE

        # Favor immediate outward movement, with some
        # additional consideration of longer-term progress.
        return max(
            currents,
            key=lambda depth: (
                2 * _distance_sq(danger, currents[depth])
                + _distance_sq(
                    danger,
                    (
                        3 * currents[depth][0],
                        3 * currents[depth][1],
                    ),
                )
            ),
        )

    # -----------------------------------------------------
    # 5. Multi-current and wraparound route generation
    # -----------------------------------------------------

    def _candidate_routes(
        self,
        goal,
        currents,
        restricted=False,
        desired_arrival=0,
        short_routes=True,
    ):
        """Generate feasible one- and two-current routes."""

        plans = set()

        def add(a, na, b=None, nb=0):
            na, nb = int(na), int(nb)

            if na < 0 or nb < 0:
                return

            if not 1 <= na + nb <= _MAX_ROUTE:
                return

            if b is None or nb == 0:
                if na:
                    plans.add(((a, na),))
                return

            if na == 0:
                plans.add(((b, nb),))
                return

            if a == b:
                plans.add(((a, na + nb),))
                return

            plans.add(((a, na), (b, nb)))
            plans.add(((b, nb), (a, na)))

        depths = tuple(currents)

        if short_routes:
            horizons = (1, 2, 8, 24)

            if restricted:
                horizons += (48,)

            for n in horizons:
                for a in depths:
                    add(a, n)

                    for b in depths:
                        add(a, n, b, n)

        # Restricted currents may require traveling
        # forward around the torus rather than backward.
        wraps = range(-2, 3) if restricted else range(-1, 2)

        for k in wraps:
            for l in wraps:
                gx = goal[0] + 256 * k
                gy = goal[1] + 256 * l

                # Single-current routes.
                for depth, (vx, vy) in currents.items():
                    speed_sq = vx * vx + vy * vy

                    if speed_sq == 0:
                        continue

                    n = (gx * vx + gy * vy) / speed_sq

                    for days in (floor(n), ceil(n)):
                        add(depth, days)

                # Two-current routes.
                for a, b in combinations(depths, 2):
                    ax, ay = currents[a]
                    bx, by = currents[b]

                    determinant = ax * by - ay * bx

                    if abs(determinant) > 1e-6:
                        na = (gx * by - gy * bx) / determinant

                        nb = (ax * gy - ay * gx) / determinant

                        for i in (floor(na), ceil(na)):
                            for j in (floor(nb), ceil(nb)):
                                add(a, i, b, j)

                    # Also consider routes with a specified
                    # total duration for seasonal timing.
                    if desired_arrival > 0:
                        dx = ax - bx
                        dy = ay - by

                        norm = dx * dx + dy * dy

                        if norm < 1e-6:
                            continue

                        for total in (
                            desired_arrival - 4,
                            desired_arrival,
                            desired_arrival + 4,
                        ):
                            if not 1 <= total <= _MAX_ROUTE:
                                continue

                            na = (
                                (gx - total * bx) * dx + (gy - total * by) * dy
                            ) / norm

                            na = max(0, min(total, round(na)))

                            add(a, na, b, total - na)

        return plans

    @staticmethod
    def _endpoint(plan, currents):
        x, y, days = 0.0, 0.0, 0

        for depth, duration in plan:
            vx, vy = currents[depth]

            x += duration * vx
            y += duration * vy
            days += duration

        return (_wrap(x), _wrap(y)), days

    def _estimate_eta(self, goal, currents):
        if goal is None:
            return float("inf")

        if _distance(goal, (0, 0)) < 0.3 * _RADIUS:
            return 0

        _, station_keeping, _ = self._current_geometry(currents)

        best = float("inf")

        for plan in self._candidate_routes(
            goal,
            currents,
            restricted=not station_keeping,
            short_routes=False,
        ):
            endpoint, days = self._endpoint(plan, currents)

            if _distance(endpoint, goal) < 0.35 * _RADIUS:
                best = min(best, days)

        return best

    # -----------------------------------------------------
    # 6. Route evaluation and seasonal planning
    # -----------------------------------------------------

    def _route_statistics(
        self,
        plan,
        currents,
        danger,
        center=None,
        wait=0,
        need=0,
        extend=False,
    ):
        """Estimate predator exposure and useful occupancy."""

        x, y = 0.0, 0.0
        elapsed = 0

        exposure = 0
        near_danger = 0
        useful_days = 0

        def move(depth, duration):
            nonlocal x, y, elapsed
            nonlocal exposure, near_danger, useful_days

            vx, vy = currents[depth]

            for _ in range(duration):
                x = _wrap(x + vx)
                y = _wrap(y + vy)
                elapsed += 1

                clearance = self._clearance(danger, (x, y))

                if clearance <= 0:
                    exposure += 1
                elif clearance < 0.2 * _RADIUS:
                    near_danger += 1

                if (
                    center is not None
                    and wait <= elapsed < wait + need
                    and clearance > 0
                    and _distance(center, (x, y)) <= _RADIUS
                ):
                    useful_days += 1

        for depth, duration in plan:
            move(depth, duration)

        # For arrival-timing decisions, estimate what
        # would happen if we drifted slowly after arrival.
        if extend and Depth.DEEP in currents:
            extra = max(0, wait + need - elapsed)

            if extra:
                move(Depth.DEEP, min(extra, _MAX_ROUTE))

        return exposure, near_danger, useful_days

    def _travel(
        self,
        goal,
        center,
        danger,
        currents,
        weight,
        restricted=False,
        wait=0,
        need=0,
        timed=False,
        avoid=None,
    ):
        """Plan toward direct or detour destinations."""

        # Only consider explicit arrival timing within
        # a tractable planning horizon.
        arrival = min(wait, _MAX_ROUTE) if timed and wait > 0 else 0

        goals = (goal,) + self._detours(goal, danger)

        candidates = {}

        # Approximate continuation speed in map units/day.
        nominal_speed = 10 / _CELL

        for waypoint in goals:
            detour_remaining = _distance(waypoint, goal)

            plans = self._candidate_routes(
                waypoint,
                currents,
                restricted=restricted,
                desired_arrival=arrival,
            )

            for plan in plans:
                endpoint, days = self._endpoint(plan, currents)

                error = _distance(endpoint, waypoint)

                score = days + error / nominal_speed + detour_remaining / nominal_speed

                # Don't reject necessary wraparound
                # routes simply because they initially
                # increase the shortest wrapped distance.
                if restricted and error > 0.35 * _RADIUS:
                    score += 60

                if arrival:
                    early = max(0, arrival - days)
                    late = max(0, days - arrival)

                    score += 1.5 * early + late

                # Recovery: discourage repeating a current
                # associated with sustained lack of progress.
                if avoid is not None and plan[0][0] == avoid:
                    score += 12

                previous = candidates.get(plan, float("inf"))

                candidates[plan] = min(previous, score)

        if not candidates:
            return None

        # Prefer deterministic tie-breaking before
        # applying randomized recovery at the policy level.
        ranked = sorted(
            candidates,
            key=lambda plan: (
                candidates[plan],
                tuple((int(d), n) for d, n in plan),
            ),
        )

        # Evaluate predator exposure on a shortlist.
        shortlist = ranked[:12]

        # Ensure routes beginning with every available
        # current are represented.
        for depth in currents:
            count = 0

            for plan in ranked:
                if plan[0][0] == depth:
                    shortlist.append(plan)
                    count += 1

                    if count >= 2:
                        break

        shortlist = tuple(dict.fromkeys(shortlist))

        def score(plan):
            exposure, near, useful = self._route_statistics(
                plan,
                currents,
                danger,
                center=center,
                wait=arrival,
                need=need,
                extend=bool(arrival),
            )

            # Probability of surviving the predicted
            # number of predator-zone days.
            survival = 0.95**exposure

            risk = weight * (1 - survival) + 0.5 * near + 0.25 * exposure

            value = candidates[plan] + risk

            if arrival:
                value -= 4 * useful

            return value

        return min(shortlist, key=score)

    # -----------------------------------------------------
    # 7. Multi-day zone retention
    # -----------------------------------------------------

    def _hold(
        self,
        goal,
        center,
        danger,
        currents,
        weight,
        wait=0,
        need=0,
        aligned=False,
    ):
        """Maximize useful zone occupancy, not just proximity."""

        if not currents:
            return Depth.DEEP

        best_depth = Depth.DEEP
        best_score = float("inf")

        leg = _HOLD_HORIZON // 2

        for first in currents:
            for second in currents:
                plan = (
                    (first, leg),
                    (second, leg),
                )

                endpoint, _ = self._endpoint(plan, currents)

                exposure, near, useful = self._route_statistics(
                    plan,
                    currents,
                    danger,
                    center=center,
                    wait=wait,
                    need=need,
                )

                # Count how many of the next 16 days
                # remain inside the useful zone.
                _, _, occupancy = self._route_statistics(
                    plan,
                    currents,
                    danger,
                    center=center,
                    wait=0,
                    need=_HOLD_HORIZON + 1,
                )

                score = (
                    0.04 * _distance_sq(endpoint, goal)
                    + weight * (1 - 0.95**exposure)
                    + near
                    - 3 * occupancy
                    - 5 * useful
                )

                vx, vy = currents[first]

                # Avoid immediately drifting out or
                # entering danger.
                score += 0.01 * self._risk(danger, (vx, vy))

                if _distance(center, (vx, vy)) > _RADIUS:
                    score += 15

                # If currents are aligned, movement
                # toward the center is less important
                # than slowing down our traversal.
                speed = hypot(vx, vy)

                if aligned:
                    score += 1.5 * speed
                else:
                    score += 0.1 * speed

                if score < best_score:
                    best_score = score
                    best_depth = first

        return best_depth

    def _can_wait(self, center, danger, currents, wait, need):
        """Can slow drift retain enough useful future days?"""

        if Depth.DEEP not in currents:
            return False

        duration = min(_MAX_ROUTE, wait + max(1, need))

        _, _, useful = self._route_statistics(
            ((Depth.DEEP, duration),),
            currents,
            danger,
            center=center,
            wait=wait,
            need=need,
        )

        return useful >= max(1, need // 2)

    # -----------------------------------------------------
    # 8. Navigation history and failure recovery
    # -----------------------------------------------------

    @staticmethod
    def _clear_route(memory):
        if len(memory) >= 36:
            for i in range(32, 36):
                memory[i] = 0

    def _update_history(self, memory, target, goal):
        """Detect stagnation when additional memory exists."""

        if len(memory) < 32:
            return 0

        if goal is None:
            memory[28] = 0
            memory[29] = 0

            self._clear_route(memory)

            return 0

        distance = round(hypot(*goal) * 100)
        previous = _read_u16(memory, 30)

        if memory[28] != target:
            memory[28] = target
            memory[29] = 0

            self._clear_route(memory)

        elif distance >= previous - 30:
            memory[29] = min(255, memory[29] + 1)

        else:
            memory[29] = max(0, memory[29] - 2)

        _write_u16(memory, 30, distance)

        return memory[29]

    def _cache_route(self, memory, plan):
        if len(memory) < 36 or not plan:
            return

        self._clear_route(memory)

        first, days = plan[0]

        memory[32] = int(first) + 1

        # Commit for at most four days before replanning.
        memory[33] = min(days, 4)

        # Preserve the transition only if we actually
        # complete the first planned leg.
        if len(plan) > 1 and days <= 4:
            second, duration = plan[1]

            memory[34] = int(second) + 1
            memory[35] = min(duration, 4)

    def _cached_depth(self, memory, currents, danger):
        if len(memory) < 36:
            return None

        if memory[33] == 0 and memory[35] > 0:
            memory[32] = memory[34]
            memory[33] = memory[35]
            memory[34] = 0
            memory[35] = 0

        if memory[32] == 0 or memory[33] == 0:
            return None

        depth = Depth(memory[32] - 1)

        if depth not in currents:
            self._clear_route(memory)
            return None

        # Never follow a cached plan blindly into danger.
        if self._clearance(danger, currents[depth]) <= 0:
            self._clear_route(memory)
            return None

        memory[33] -= 1

        return depth

    # -----------------------------------------------------
    # Exploration
    # -----------------------------------------------------

    def _explore(self, s, currents, danger, force=False):
        candidates = [
            depth
            for depth in _SEARCH_DEPTHS
            if (depth not in currents or self._clearance(danger, currents[depth]) > 0)
        ]

        if not candidates:
            if currents:
                return min(
                    currents,
                    key=lambda depth: self._risk(danger, currents[depth]),
                )

            return Depth.SURFACE

        # Sustained rides with occasional randomized
        # switches improve coverage and diversify agents.
        if force or s.depth not in candidates or self.rng.randrange(12) == 0:
            return self.rng.choice(candidates)

        return s.depth

    # -----------------------------------------------------
    # Small-memory strategy
    # -----------------------------------------------------

    def _simple(self, s, breeding, inside):
        if s.in_predator_zone:
            return Depth.SURFACE

        memory = s.memory

        if inside:
            if s.depth != Depth.DEEP:
                memory[0] = 1 + int(breeding) * 4 + int(s.depth)

            return Depth.DEEP

        if s.depth == Depth.DEEP and memory[0] != 0:
            previous_target, depth = divmod(memory[0] - 1, 4)

            if previous_target == int(breeding):
                return Depth(depth)

        if s.depth == Depth.DEEP or self.rng.randrange(8) == 0:
            return self.rng.choice(_SEARCH_DEPTHS)

        return s.depth

    # -----------------------------------------------------
    # 2-byte strategy
    # -----------------------------------------------------

    def _two_bytes(self):
        pass

    # -----------------------------------------------------
    # 3-byte strategy
    # -----------------------------------------------------

    def _three_bytes(self, s: JellyfishSnapshot) -> dict[Depth, tuple[float, float]]:
        
        """Save the observed heading and read the known currents in cells per day."""
        
        memory = s.memory
        packed = _read_u16(memory, 0) # 16 bits
        headings = packed & _COMPACT_HEADING_MASK # mask to 12 bits
        currents = {}
        place_value = 1

        for depth, sectors in zip(_DEPTHS, _COMPACT_HEADING_SECTORS, strict=True):
            
            base = sectors + 1
            headings, code = divmod(headings, base)
            
            if depth == s.depth:
                observed = _heading_code(s.heading, sectors)
                _write_u16(memory, 0, packed + (observed - code) * place_value)
                vx, vy = s.velocity
                currents[depth] = vx / _CELL, vy / _CELL
            
            elif code:
                angle = tau * (code - 1) / sectors
                currents[depth] = _current_velocity(depth, angle)
            
            place_value *= base

        return currents

    # -----------------------------------------------------
    # Main policy
    # -----------------------------------------------------

    def act(self, s: JellyfishSnapshot) -> Action:
        memory = s.memory

        eat = s.season == Season.SUMMER and s.in_feeding_zone

        reproduce = (
            s.season == Season.WINTER
            and s.in_breeding_zone
            and s.reproduction_capacity > 0
        )

        def action(depth):
            return Action(
                depth=depth,
                eat=eat,
                reproduce=reproduce,
            )

        # Very small memory: remember successful currents.
        if len(memory) < 3:
            breeding = (
                s.season in (Season.FALL, Season.WINTER) and s.reproduction_capacity > 0
            )

            inside = s.in_breeding_zone if breeding else s.in_feeding_zone

            return action(self._simple(s, breeding, inside))

        if len(memory) == 3:
            currents = self._three_bytes(s)
        else:
            currents = self._observe_currents(s)

        initial_target = (
            _BREEDING
            if (
                s.season in (Season.FALL, Season.WINTER) and s.reproduction_capacity > 0
            )
            else _FOOD
        )

        self._update_map(s, initial_target)

        danger = _read_site(memory, _PREDATOR)

        # Immediate predator escape overrides navigation.
        if s.in_predator_zone:
            self._clear_route(memory)

            return action(self._escape(currents, danger))

        # Learn every current before route planning.
        for depth in _DEPTHS:
            if depth not in currents:
                return action(depth)

        aligned, station_keeping, flow = self._current_geometry(currents)

        restricted = not station_keeping

        target = self._choose_target(s, currents, danger)

        inside = s.in_breeding_zone if target == _BREEDING else s.in_feeding_zone

        center = _read_site(memory, target)

        wait, need = self._season_window(s, target)

        weight = self._risk_weight(s, target)

        # Partial-memory configuration: target cannot
        # be stored, but currents can still be learned.
        if center is None:
            self._clear_route(memory)

            if inside:
                return action(Depth.DEEP)

            return action(self._explore(s, currents, danger))

        # During preparation seasons, aim upstream
        # when station-keeping is impossible.
        upstream = flow if restricted and wait > 0 else None

        goal = self._safe_goal(center, danger, upstream=upstream)

        # -------------------------------------------------
        # Already inside the useful zone
        # -------------------------------------------------

        if inside:
            self._update_history(memory, target, None)

            self._clear_route(memory)

            # If we can remain in place until the useful
            # season, loitering is appropriate.
            should_hold = (
                wait == 0
                or station_keeping
                or wait > _MAX_ROUTE
                or self._can_wait(center, danger, currents, wait, need)
            )

            if should_hold:
                return action(
                    self._hold(
                        goal,
                        center,
                        danger,
                        currents,
                        weight,
                        wait=wait,
                        need=need,
                        aligned=aligned,
                    )
                )

            # Otherwise plan a timed migration, possibly
            # leaving the zone and returning later.

        # -------------------------------------------------
        # Navigation and failure recovery
        # -------------------------------------------------

        stalled = self._update_history(memory, target, goal)

        if stalled >= 12:
            self._clear_route(memory)

            if len(memory) >= 32:
                memory[29] = 0

            # Try a route beginning with another current.
            avoid = s.depth

        else:
            avoid = None

        if not inside and stalled < 12:
            cached = self._cached_depth(memory, currents, danger)

            if cached is not None:
                return action(cached)

        # A small probability of randomized recovery
        # provides an escape from deterministic loops
        # without requiring navigation-history bytes.
        if not inside and self.rng.randrange(80) == 0:
            self._clear_route(memory)

            return action(self._explore(s, currents, danger, force=True))

        # Only request timed arrival when reaching the
        # zone too early would be problematic.
        timed = restricted and 0 < wait <= _MAX_ROUTE

        plan = self._travel(
            goal=goal,
            center=center,
            danger=danger,
            currents=currents,
            weight=weight,
            restricted=restricted,
            wait=wait,
            need=need,
            timed=timed,
            avoid=avoid,
        )

        if plan is None:
            self._clear_route(memory)

            return action(self._explore(s, currents, danger, force=True))

        depth = plan[0][0]

        # Extra memory permits limited commitment to a
        # wraparound route rather than replanning into
        # the same local minimum every day.
        if restricted or stalled >= 12:
            self._cache_route(memory, plan)

            if len(memory) >= 36 and memory[33] > 0:
                memory[33] -= 1

        return action(depth)
