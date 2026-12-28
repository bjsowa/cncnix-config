"""Material removal and collision detection for a lathe with two tools on one slide.

Everything is computed in the plane through the spindle axis. z is measured from
the chuck face, positive away from the chuck. Radii are measured from the spindle
axis towards the side the tool is on, so a tip past the axis has a negative radius.
All lengths are in mm.
"""

import math
import re
from collections import namedtuple

import numpy as np

# One servo cycle of the machine, in the order of the sampler pins.
Sample = namedtuple("Sample", "x_motor z_motor motion_type spindle_on "
                              "tool_number homed program_line "
                              "auto_mode")

RAPID = 1  # motion.motion-type of a G0 move


class Part:
    """Convex part of a tool, as (z, radius) points relative to the tip."""

    def __init__(self, outline):
        self.outline = np.array(outline, dtype=float)
        self._z, self._radius = self._lower_edge()
        self.z_min, self.z_max = self._z[0], self._z[-1]

    def _lower_edge(self):
        """Points from the lowest z to the highest z along the side facing the axis."""
        points = self.outline
        first, last = np.argmin(points[:, 0]), np.argmax(points[:, 0])
        steps = (last - first) % len(points) + 1
        edge = points[(first + np.arange(steps)) % len(points)]
        return edge[:, 0], edge[:, 1]

    def radius_at(self, z):
        return np.interp(z, self._z, self._radius)


class HolderShape(namedtuple("HolderShape", "insert_edge insert_thickness head_length "
                                            "functional_width shank_width shank_height "
                                            "length")):
    """Dimensions of an external turning tool holder and its insert.

    head_length and length are measured from the tip along the shank,
    functional_width from the tip to the far side of the shank.
    """


# 93 degree holder for 35 degree inserts, VCMT 1604
SVJC_2020K16 = HolderShape(insert_edge=16.6, insert_thickness=4.76, head_length=29.5,
                           functional_width=25, shank_width=20, shank_height=20,
                           length=125)


class Tool:
    """Insert, holder and tool post, with the insert angles taken from the tool table.

    The angles are the directions of the two insert edges from Z+, with X+ pointing
    away from the axis.
    """

    # Gap between the insert edges and the holder below them
    INSERT_OVERHANG = 1
    # The tool post, measured from the tip like the holder. It covers the shank and
    # extends past it towards the chuck.
    POST_START, POST_END, POST_WIDTH = 35, 75, 45

    def __init__(self, number, centre_x, x_sign, table_entry, tip_z=0, face_up=True,
                 shape=SVJC_2020K16):
        self.number = number
        self.centre_x = centre_x
        self.tip_z = tip_z
        self.x_sign = x_sign
        self.face_up = face_up
        self.shape = shape
        low, high = sorted((table_entry.front_angle, table_entry.back_angle))
        # The body is on this side of the tip in z.
        side = 1 if low + high < 180 else -1
        nose = table_entry.diameter / 2
        nose_centre = np.array([side * nose, nose])

        self.insert = Part(self._insert_outline(nose_centre, nose, low, high))
        self.head = Part(self._head_outline(nose_centre, nose, low, high))
        # Stock higher than this above the tip passes over the insert, into the head.
        self.max_depth = shape.insert_edge * max(math.sin(math.radians(a))
                                                 for a in (low, high))
        near = shape.functional_width - shape.shank_width
        self.shank = Part(self._box(side * near, side * shape.functional_width,
                                    shape.head_length, shape.length))
        self.post = Part(self._box(self.shank.z_max - self.POST_WIDTH, self.shank.z_max,
                                   self.POST_START, self.POST_END))

    @property
    def holder(self):
        return self.head, self.shank, self.post

    def tip_radius(self, x_motor):
        return self.x_sign * (x_motor - self.centre_x)

    def _insert_outline(self, nose_centre, nose, low, high):
        """Counter-clockwise rhombus with the nose rounded."""
        corner = self._corner(nose_centre, nose, low, high)
        edges = [self.shape.insert_edge * self._direction(a) for a in (high, low)]
        normals = np.arange(high + 90, low + 270.5)
        arc = nose_centre + nose * self._direction(normals)
        return np.vstack((corner + edges[0], arc, corner + edges[1],
                          corner + edges[0] + edges[1]))

    def _head_outline(self, nose_centre, nose, low, high):
        """Counter-clockwise triangle inside the insert edges, up to the shank."""
        corner = self._corner(nose_centre, nose - self.INSERT_OVERHANG, low, high)
        ends = [corner + self._direction(a) * (self.shape.head_length - corner[1])
                / math.sin(math.radians(a)) for a in (high, low)]
        return np.vstack((ends[0], corner, ends[1]))

    @classmethod
    def _corner(cls, nose_centre, distance, low, high):
        """Where the two edge lines meet when they pass the nose centre at a distance."""
        half_angle = math.radians((high - low) / 2)
        return nose_centre - (distance / math.sin(half_angle)
                              * cls._direction((low + high) / 2))

    @staticmethod
    def _direction(degrees):
        angle = np.radians(degrees)
        return np.stack((np.cos(angle), np.sin(angle)), -1)

    @staticmethod
    def _box(z1, z2, bottom, top):
        left, right = sorted((z1, z2))
        return (left, bottom), (right, bottom), (right, top), (left, top)


class ToolTable:
    """Insert shapes from a LinuxCNC tool table file."""

    Entry = namedtuple("Entry", "diameter front_angle back_angle")

    def __init__(self, path):
        self._entries = {}
        with open(path) as table:
            for line in table:
                words = dict(re.findall(r"([A-Z])\s*([-+]?[\d.]+)",
                                        line.split(";")[0].upper()))
                if "T" in words:
                    self._entries[int(words["T"])] = self.Entry(
                        *(float(words.get(letter, 0)) for letter in "DIJ"))

    def entry(self, number):
        entry = self._entries.get(number)
        if entry is None:
            raise ValueError(f"tool table: T{number} is missing")
        angles = entry.front_angle, entry.back_angle
        if entry.diameter <= 0 or angles[0] == angles[1] \
                or not all(0 < angle < 180 for angle in angles):
            raise ValueError(f"tool table: T{number} needs a nose diameter (D) and "
                             "two different edge angles (I, J) between 0 and 180")
        return entry


class Stock:
    """Round stock from z = start, stored as its radius in slices along z."""

    SLICE = 0.1

    def __init__(self, radius, length, start=0):
        self._full_radius = radius
        self._start = start
        self._z = start + (np.arange(round(length / self.SLICE)) + 0.5) * self.SLICE
        self.revision = 0
        self.reset()

    def reset(self):
        self.radii = np.full(len(self._z), float(self._full_radius))
        self.revision += 1

    def overlap(self, part, tip_z, tip_radius):
        """How deep the part reaches into the stock."""
        covered, radius = self._under(part, tip_z, tip_radius)
        return float(np.max(self.radii[covered] - radius, initial=0))

    def cut(self, part, tip_z, tip_radius):
        """Remove the material the part reaches. Returns the depth of cut."""
        depth = self.overlap(part, tip_z, tip_radius)
        if depth > 0:
            covered, radius = self._under(part, tip_z, tip_radius)
            self.radii[covered] = np.minimum(self.radii[covered], radius)
            self._drop_parted_off()
            self.revision += 1
        return depth

    def profile(self):
        """(z, radius) points of the outline, without points on straight lines."""
        length = np.count_nonzero(self.radii)
        if length == 0:
            return np.empty((0, 2))
        radii = self.radii[:length]
        bend = np.abs(np.diff(radii, 2)) > 1e-4
        keep = np.concatenate(([True], bend, [True]))[:length]
        end = self._start + length * self.SLICE
        return np.vstack(((self._start, radii[0]),
                          np.column_stack((self._z[:length], radii))[keep],
                          (end, radii[-1])))

    def _under(self, part, tip_z, tip_radius):
        """Slices the part covers, and the radius its lower edge has at each."""
        first, last = np.searchsorted(
            self._z, (tip_z + part.z_min, tip_z + part.z_max))
        covered = slice(first, last)
        radius = tip_radius + part.radius_at(self._z[covered] - tip_z)
        return covered, np.maximum(radius, 0)

    def _drop_parted_off(self):
        """Remove whatever a cut to the axis separated from the chuck."""
        through = np.flatnonzero(self.radii == 0)
        if len(through):
            self.radii[through[0]:] = 0


class Obstacle:
    """Solid part of the headstock: everything below radius on the chuck side of z_end."""

    def __init__(self, name, z_end, radius):
        self.name = name
        self._z_end = z_end
        self._radius = radius

    def overlap(self, part, tip_z, tip_radius):
        z_max = min(part.z_max, self._z_end - tip_z)
        if z_max <= part.z_min:
            return 0
        z = np.linspace(part.z_min, z_max, 50)
        return self._radius - tip_radius - float(np.min(part.radius_at(z)))


class WarningLog:
    """Collisions, one entry per contact."""

    # Cycles without contact after which the same collision counts as a new one.
    SEPARATION = 200

    def __init__(self):
        self.clear()

    def clear(self):
        self.messages = []
        self.tools = set()
        self._last_contact = {}

    def report(self, cycle, tool, problem, sample):
        key = tool.number, problem
        last = self._last_contact.get(key)
        self._last_contact[key] = cycle
        if last is not None and cycle - last <= self.SEPARATION:
            return
        self.tools.add(tool.number)
        line = f", line {sample.program_line}" if sample.auto_mode else ""
        self.messages.append(
            f"T{tool.number} {problem} (motor X {sample.x_motor:.2f} "
            f"Z {sample.z_motor:.2f}{line})")


class CuttingSimulation:
    """Moves both tools through the stock, one servo cycle at a time."""

    # Contact below this depth is rounding, not a cut.
    MIN_DEPTH = 0.02

    def __init__(self, tools, stock, obstacles, chuck_face_z):
        self.stock = stock
        self.warnings = WarningLog()
        self._tools = tools
        self._obstacles = obstacles
        self._chuck_face_z = chuck_face_z
        self._previous = None
        self._cycle = 0

    def new_stock(self):
        self.stock.reset()
        self.warnings.clear()

    def process(self, sample):
        self._cycle += 1
        previous, self._previous = self._previous, sample
        # Motor positions mean nothing until the machine is homed.
        if not sample.homed or previous is None or not previous.homed:
            return
        distance = max(abs(sample.x_motor - previous.x_motor),
                       abs(sample.z_motor - previous.z_motor))
        if distance < 1e-7:
            return
        steps = math.ceil(distance / Stock.SLICE)
        for step in range(1, steps + 1):
            position = sample._replace(
                x_motor=previous.x_motor
                + (sample.x_motor - previous.x_motor) * step / steps,
                z_motor=previous.z_motor
                + (sample.z_motor - previous.z_motor) * step / steps)
            for tool in self._tools:
                self._move_tool(tool, position, previous)

    def _move_tool(self, tool, sample, previous):
        at = (sample.z_motor + tool.tip_z - self._chuck_face_z,
              tool.tip_radius(sample.x_motor))

        depth = self.stock.cut(tool.insert, *at)
        if depth > self.MIN_DEPTH:
            for problem in self._cutting_problems(tool, sample, previous):
                self._warn(tool, problem, sample)
        if depth > tool.max_depth or any(
                self.stock.overlap(part, *at) > self.MIN_DEPTH for part in tool.holder):
            self._warn(tool, "holder hit the stock", sample)
        for obstacle in self._obstacles:
            if any(obstacle.overlap(part, *at) > self.MIN_DEPTH
                   for part in (tool.insert, *tool.holder)):
                self._warn(tool, f"hit the {obstacle.name}", sample)

    def _cutting_problems(self, tool, sample, previous):
        if tool.number != sample.tool_number:
            yield "hit the stock while not in use"
            return
        if self._is_retract(tool, sample, previous):
            return
        if sample.motion_type == RAPID and previous.motion_type == RAPID:
            yield "hit the stock in a rapid move"
        if not sample.spindle_on:
            yield "cut with the spindle stopped"

    @staticmethod
    def _is_retract(tool, sample, previous):
        """Moving straight out, which only wipes the shoulder the insert just cut."""
        outwards = tool.tip_radius(sample.x_motor) - tool.tip_radius(previous.x_motor)
        return outwards > 0 and abs(sample.z_motor - previous.z_motor) < outwards / 10

    def _warn(self, tool, problem, sample):
        self.warnings.report(self._cycle, tool, problem, sample)
