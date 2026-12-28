#!/usr/bin/env python3
"""3D view of a lathe with a tool on each side of the stock, on one X slide.

The slide follows the motor positions, so it shows the physical motion
whichever way the X axis currently points. The tools remove material from the
stock, and collisions are listed above the view.

View coordinates: x along the spindle, away from the chuck; y towards the
rear of the machine; z up. The origin is the spindle centre at the chuck face.
"""

import os
import tkinter

import hal
import linuxcnc
import numpy as np
import vismach
from OpenGL.GL import (
    GL_FLOAT, GL_NORMAL_ARRAY, GL_POLYGON, GL_QUADS, GL_VERTEX_ARRAY, glBegin,
    glDisableClientState, glDrawArrays, glEnableClientState, glEnd, glNormal3f,
    glNormalPointer, glVertex3f, glVertexPointer,
)
from vismach import (
    Box, Capture, Collection, Color, CylinderX, HalTranslate, Translate,
)

from stock_sim import (
    CuttingSimulation, Obstacle, Sample, Stock, Tool, ToolTable,
)

GREY = (0.55, 0.55, 0.6, 1)
DARK_GREY = (0.3, 0.3, 0.33, 1)
STOCK_COLOR = (0.8, 0.6, 0.35, 1)
IDLE_COLOR = (0.45, 0.45, 0.45, 1)
ACTIVE_COLOR = (1, 0.85, 0, 1)
CRASH_COLOR = (0.9, 0.1, 0.1, 1)


class ModelConfig:
    """Geometry and tools from the INI file and the tool table."""

    def __init__(self, ini_path):
        self._ini = linuxcnc.ini(ini_path)
        self.chuck_face_z = self._number("SIM_MODEL", "CHUCK_FACE_Z")
        self.spindle_radius = self._number("SIM_MODEL", "SPINDLE_DIAMETER") / 2
        self.stock_start = (self._number("SIM_MODEL", "STOCK_START_Z")
                            - self.chuck_face_z)
        self.stock_radius = self._number("SIM_MODEL", "STOCK_DIAMETER") / 2
        self.stock_length = self._number("SIM_MODEL", "STOCK_LENGTH")
        self._table = ToolTable(os.path.join(os.path.dirname(ini_path),
                                             self._text("EMCIO", "TOOL_TABLE")))
        self.rear_tool = self._tool("REAR_TOOL", x_sign=1)
        self.front_tool = self._tool("FRONT_TOOL", x_sign=-1)
        self.tools = self.rear_tool, self.front_tool

    def _tool(self, name, x_sign):
        number = int(self._number("LATHE_TOOLS", name))
        face = self._text("SIM_MODEL", name + "_FACE")
        if face not in ("up", "down"):
            raise ValueError(f"INI file: [SIM_MODEL]{name}_FACE must be up or down")
        return Tool(number, self._number("SIM_MODEL", name + "_X"), x_sign,
                    self._table.entry(number),
                    tip_z=self._number("SIM_MODEL", name + "_Z"), face_up=face == "up")

    def _text(self, section, name):
        value = self._ini.find(section, name)
        if value is None:
            raise ValueError(f"INI file: missing [{section}]{name}")
        return value

    def _number(self, section, name):
        return float(self._text(section, name))


class Machine:
    """HAL pins with the current state, and the stream of every servo cycle."""

    def __init__(self):
        self.pins = hal.component("lathe-sim-model")
        for name in ("x-motor-pos", "z-motor-pos", "x-program-pos"):
            self.pins.newpin(name, hal.HAL_FLOAT, hal.HAL_IN)
        self.pins.newpin("x-reversed", hal.HAL_BIT, hal.HAL_IN)
        self.pins.newpin("tool-number", hal.HAL_S32, hal.HAL_IN)
        self._stream = hal.stream(self.pins, hal.sampler_base, "ffsbsbsb")
        self.pins.ready()

    @property
    def tool_number(self):
        return self.pins["tool-number"]

    @property
    def lost_cycles(self):
        return self._stream.num_overruns

    def new_samples(self):
        """The servo cycles since the last call."""
        for _ in range(self._stream.depth):
            yield Sample(*self._stream.read())


class SimulationStep(Collection):
    """Brings the cutting simulation up to date before the model is drawn."""

    def __init__(self, simulation, machine):
        super().__init__([])
        self._simulation = simulation
        self._machine = machine

    def apply(self):
        for sample in self._machine.new_samples():
            self._simulation.process(sample)


class StockSurface:
    """The stock as a surface of revolution, rebuilt when it has been cut."""

    FACETS = 48

    def __init__(self, stock):
        self._stock = stock
        self._revision = None
        self._vertices = self._normals = None

    def draw(self):
        if self._revision != self._stock.revision:
            self._revision = self._stock.revision
            self._build(self._stock.profile())
        if not len(self._vertices):
            return
        glEnableClientState(GL_VERTEX_ARRAY)
        glEnableClientState(GL_NORMAL_ARRAY)
        glVertexPointer(3, GL_FLOAT, 0, self._vertices)
        glNormalPointer(GL_FLOAT, 0, self._normals)
        glDrawArrays(GL_QUADS, 0, len(self._vertices))
        glDisableClientState(GL_NORMAL_ARRAY)
        glDisableClientState(GL_VERTEX_ARRAY)

    def _build(self, profile):
        if len(profile):
            profile = np.vstack(((profile[0, 0], 0), profile, (profile[-1, 0], 0)))
        start, end = profile[:-1], profile[1:]
        along = end - start
        length = np.hypot(along[:, 0], along[:, 1])
        start, end, along = (a[length > 0] for a in (start, end, along))
        along = along / length[length > 0][:, None]
        normal = np.column_stack((-along[:, 1], along[:, 0]))

        angles = np.linspace(0, 2 * np.pi, self.FACETS + 1)
        corners = (start, angles[:-1]), (end, angles[:-1]), \
                  (end, angles[1:]), (start, angles[1:])
        self._vertices = self._revolve(corners)
        self._normals = self._revolve([(normal, a) for _, a in corners])

    @staticmethod
    def _revolve(corners):
        """One quad per profile segment and facet, from its four corners."""
        quads = [np.stack(np.broadcast_arrays(points[:, None, 0],
                                              points[:, None, 1] * np.cos(angles),
                                              points[:, None, 1] * np.sin(angles)), -1)
                 for points, angles in corners]
        return np.stack(quads, 2).reshape(-1, 3).astype(np.float32)


class Plate:
    """Flat convex plate: an outline in x and y between two heights."""

    def __init__(self, outline, bottom, top):
        self._outline = outline
        self._bottom, self._top = bottom, top

    def draw(self):
        for height, normal in (self._bottom, -1), (self._top, 1):
            glBegin(GL_POLYGON)
            glNormal3f(0, 0, normal)
            for x, y in self._outline:
                glVertex3f(x, y, height)
            glEnd()
        glBegin(GL_QUADS)
        for (x1, y1), (x2, y2) in zip(self._outline,
                                      np.roll(self._outline, -1, axis=0)):
            length = np.hypot(x2 - x1, y2 - y1) or 1
            glNormal3f((y2 - y1) / length, (x1 - x2) / length, 0)
            glVertex3f(x1, y1, self._bottom)
            glVertex3f(x2, y2, self._bottom)
            glVertex3f(x2, y2, self._top)
            glVertex3f(x1, y1, self._top)
        glEnd()


class StateColor(Color):
    """Colours its parts with whatever choose_color returns."""

    def __init__(self, choose_color, parts):
        super().__init__(choose_color(), parts)
        self._choose_color = choose_color

    def apply(self):
        self.color = self._choose_color()
        super().apply()


class ActiveTip(Translate):
    """Places the traced point on the tip of the loaded tool."""

    def __init__(self, parts, machine, config):
        super().__init__(parts, 0, 0, 0)
        self._machine = machine
        self._config = config

    def apply(self):
        front = self._machine.tool_number == self._config.front_tool.number
        tool = self._config.front_tool if front else self._config.rear_tool
        self.where = tool.tip_z, -tool.centre_x, 0
        super().apply()


class ControlPanel:
    """Machine state, collision warnings and the New stock button above the 3D view.

    Passed to vismach as its HUD: vismach sets app to the 3D widget and calls
    draw() on every redraw.
    """

    MAX_PLOT_POINTS = 10000
    MAX_WARNINGS = 6

    def __init__(self, machine, simulation):
        self.app = None
        self._machine = machine
        self._simulation = simulation
        self._status = None
        self._warnings = None

    def draw(self):
        if self._status is None:
            self._create_widgets()
        self._show(self._status, self._status_text())
        self._show_warnings()
        # vismach fails when its trace buffer reaches 16000 points.
        del self.app.plotdata[:-self.MAX_PLOT_POINTS]

    def _create_widgets(self):
        self.app.winfo_toplevel().title("my-lathe-sim: 3D model")
        bar = tkinter.Frame(self.app.master)
        bar.pack(side="top", fill="x", before=self.app)
        self._status = tkinter.Label(bar, font="TkFixedFont", anchor="w",
                                     justify="left", padx=6, pady=4)
        self._status.pack(side="left")
        tkinter.Button(bar, text="New stock", command=self._new_stock).pack(
            side="right", padx=6, pady=4)
        self._warnings = tkinter.Label(self.app.master, font="TkFixedFont",
                                       anchor="w", justify="left", padx=6, pady=4,
                                       background="#b00000", foreground="white")

    def _new_stock(self):
        self._simulation.new_stock()
        self.app.plotclear()

    @staticmethod
    def _show(label, text):
        if label["text"] != text:
            label["text"] = text

    def _status_text(self):
        pins = self._machine.pins
        direction = "reversed" if pins["x-reversed"] else "normal"
        return (f"Tool T{self._machine.tool_number}   X direction: {direction}\n"
                f"X motor {pins['x-motor-pos']:8.3f}   "
                f"X program {pins['x-program-pos']:8.3f} (radius)")

    def _show_warnings(self):
        messages = list(self._simulation.warnings.messages)
        hidden = len(messages) - self.MAX_WARNINGS
        if hidden > 0:
            messages = [*messages[:self.MAX_WARNINGS], f"... and {hidden} more"]
        if self._machine.lost_cycles:
            messages.append("Stock may be wrong: the 3D view was too slow to "
                            "follow the machine")
        self._show(self._warnings, "\n".join(messages))
        if messages and not self._warnings.winfo_manager():
            self._warnings.pack(side="top", fill="x", before=self.app)
        elif not messages and self._warnings.winfo_manager():
            self._warnings.pack_forget()


class LatheModel:
    CHUCK_RADIUS = 55
    CHUCK_LENGTH = 40
    HEADSTOCK_RADIUS = 80
    SLIDE_TOP = -65

    def __init__(self, config, machine):
        self._config = config
        self._machine = machine
        self._simulation = CuttingSimulation(
            config.tools,
            Stock(config.stock_radius, config.stock_length, config.stock_start),
            [Obstacle("spindle", config.stock_start, config.spindle_radius),
             Obstacle("chuck", 0, self.CHUCK_RADIUS),
             Obstacle("headstock", -self.CHUCK_LENGTH, self.HEADSTOCK_RADIUS)],
            config.chuck_face_z)
        self._tip = Capture()
        self._work = Capture()

    def run(self):
        model = Translate([SimulationStep(self._simulation, self._machine),
                           self._headstock(), self._carriage()], -130, 0, 0)
        vismach.main(model, self._tip, self._work, size=330,
                     hud=ControlPanel(self._machine, self._simulation),
                     lat=-15, lon=0)

    def _headstock(self):
        size = self.HEADSTOCK_RADIUS
        cfg = self._config
        return Collection([
            Color(DARK_GREY, [Box(-130, -size, -110, -self.CHUCK_LENGTH, size, 80)]),
            Color(GREY, [CylinderX(-self.CHUCK_LENGTH, self.CHUCK_RADIUS,
                                   0, self.CHUCK_RADIUS),
                         CylinderX(0, cfg.spindle_radius,
                                   cfg.stock_start, cfg.spindle_radius)]),
            Color(STOCK_COLOR, [StockSurface(self._simulation.stock)]),
            self._work,
        ])

    def _carriage(self):
        cfg = self._config
        slide = Collection([
            Color(DARK_GREY, [Box(-65, -cfg.front_tool.centre_x - 80,
                                  self.SLIDE_TOP - 15, 65,
                                  -cfg.rear_tool.centre_x + 80, self.SLIDE_TOP)]),
            *(self._tool(tool) for tool in cfg.tools),
            ActiveTip([self._tip], self._machine, cfg),
        ])
        slide = HalTranslate([slide], self._machine.pins, "x-motor-pos", 0, 1, 0)
        slide = HalTranslate([slide], self._machine.pins, "z-motor-pos", 1, 0, 0)
        return Translate([slide], -cfg.chuck_face_z, 0, 0)

    def _tool(self, tool):
        def color(normal_color):
            crashed = tool.number in self._simulation.warnings.tools
            return CRASH_COLOR if crashed else normal_color

        def insert_color():
            active = tool.number == self._machine.tool_number
            return color(ACTIVE_COLOR if active else IDLE_COLOR)

        def plate(part, bottom, top):
            outline = part.outline * (1, tool.x_sign) + (tool.tip_z, -tool.centre_x)
            # Mirroring reverses the outline, which has to stay counter-clockwise.
            return Plate(outline[::tool.x_sign], bottom, top)

        def below_face(part, near, far):
            """Plate between two distances from the insert face, on the holder's side."""
            heights = (-far, -near) if tool.face_up else (near, far)
            return plate(part, *heights)

        return Collection([
            StateColor(insert_color, [
                below_face(tool.insert, 0, tool.shape.insert_thickness),
            ]),
            StateColor(lambda: color(GREY), [
                below_face(tool.head, tool.shape.insert_thickness,
                           tool.shape.shank_height),
                below_face(tool.shank, 0, tool.shape.shank_height),
                plate(tool.post, self.SLIDE_TOP,
                      5 if tool.face_up else tool.shape.shank_height + 5),
            ]),
        ])


if __name__ == "__main__":
    try:
        model_config = ModelConfig(os.environ["INI_FILE_NAME"])
    except ValueError as error:
        raise SystemExit(f"lathe_sim_model: {error}")
    LatheModel(model_config, Machine()).run()
