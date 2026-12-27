#!/usr/bin/env python3
"""3D view of a lathe with a tool on each side of the stock, on one X slide.

The slide follows the motor positions, so it shows the physical motion
whichever way the X axis currently points.

View coordinates: x along the spindle, away from the chuck; y towards the
rear of the machine; z up. The origin is the spindle centre at the chuck face.
"""

import os
import tkinter

import hal
import linuxcnc
import vismach
from vismach import (
    Box, Capture, Collection, Color, CylinderX, HalTranslate, Translate, TriangleXY,
)

GREY = (0.55, 0.55, 0.6, 1)
DARK_GREY = (0.3, 0.3, 0.33, 1)
STOCK_COLOR = (0.8, 0.6, 0.35, 1)
IDLE_COLOR = (0.45, 0.45, 0.45, 1)
ACTIVE_COLOR = (1, 0.85, 0, 1)


class ToolGeometry:
    """Position and orientation of a tool on the slide.

    centre_x: X motor position with the tip on the spindle centreline
    z_cut: Z direction it cuts in, -1 or 1
    y_side: side of the tip its holder is on, -1 (front) or 1 (rear)
    """

    def __init__(self, centre_x, z_cut, y_side):
        self.tip_y = -centre_x
        self._z_cut = z_cut
        self._y_side = y_side

    def x(self, distance):
        """Point at a distance from the tip, against the cutting direction."""
        return -self._z_cut * distance

    def y(self, distance):
        """Point at a distance from the tip, away from the stock."""
        return self.tip_y + self._y_side * distance


class ModelConfig:
    """Geometry and tool numbers from the INI file."""

    def __init__(self, ini_path):
        self._ini = linuxcnc.ini(ini_path)
        self.rear_tool = ToolGeometry(
            self._number("SIM_MODEL", "REAR_TOOL_X"),
            self._cutting_direction("REAR_TOOL_CUTS"), y_side=1)
        self.front_tool = ToolGeometry(
            self._number("SIM_MODEL", "FRONT_TOOL_X"),
            self._cutting_direction("FRONT_TOOL_CUTS"), y_side=-1)
        self.chuck_face_z = self._number("SIM_MODEL", "CHUCK_FACE_Z")
        self.stock_radius = self._number("SIM_MODEL", "STOCK_DIAMETER") / 2
        self.stock_length = self._number("SIM_MODEL", "STOCK_LENGTH")
        self.front_tool_number = int(self._number("LATHE_TOOLS", "FRONT_TOOL"))

    def _text(self, section, name):
        value = self._ini.find(section, name)
        if value is None:
            raise SystemExit(f"lathe_sim_model: missing [{section}]{name}")
        return value

    def _number(self, section, name):
        return float(self._text(section, name))

    def _cutting_direction(self, name):
        value = self._text("SIM_MODEL", name)
        if value not in ("-Z", "+Z"):
            raise SystemExit(f"lathe_sim_model: [SIM_MODEL]{name} must be -Z or +Z")
        return -1 if value == "-Z" else 1


class MachineState:
    """HAL pins that drive the model."""

    def __init__(self, config):
        self._front_tool_number = config.front_tool_number
        self.pins = hal.component("lathe-sim-model")
        for name in ("x-motor-pos", "z-motor-pos", "x-program-pos"):
            self.pins.newpin(name, hal.HAL_FLOAT, hal.HAL_IN)
        self.pins.newpin("x-reversed", hal.HAL_BIT, hal.HAL_IN)
        self.pins.newpin("tool-number", hal.HAL_S32, hal.HAL_IN)
        self.pins.ready()

    @property
    def tool_number(self):
        return self.pins["tool-number"]

    @property
    def front_active(self):
        return self.tool_number == self._front_tool_number

    @property
    def rear_active(self):
        return self.tool_number > 0 and not self.front_active


class ToolInsert(Color):
    """Cutting insert that lights up while its tool is loaded."""

    def __init__(self, parts, is_active):
        super().__init__(IDLE_COLOR, parts)
        self._is_active = is_active

    def apply(self):
        self.color = ACTIVE_COLOR if self._is_active() else IDLE_COLOR
        super().apply()


class ActiveTip(Translate):
    """Places the traced point on the tip of the loaded tool."""

    def __init__(self, parts, state, config):
        super().__init__(parts, 0, config.rear_tool.tip_y, 0)
        self._state = state
        self._config = config

    def apply(self):
        front = self._state.front_active
        tool = self._config.front_tool if front else self._config.rear_tool
        self.where = 0, tool.tip_y, 0
        super().apply()


class StatusBar:
    """Text above the 3D view comparing the X motor position with the program's X.

    Passed to vismach as its HUD: vismach sets app to the 3D widget and calls
    draw() on every redraw.
    """

    MAX_PLOT_POINTS = 10000

    def __init__(self, state):
        self.app = None
        self._state = state
        self._label = None

    def draw(self):
        if self._label is None:
            self._label = self._create_label()
        text = self._text()
        if self._label["text"] != text:
            self._label["text"] = text
        # vismach fails when its trace buffer reaches 16000 points.
        del self.app.plotdata[:-self.MAX_PLOT_POINTS]

    def _create_label(self):
        self.app.winfo_toplevel().title("my-lathe-sim: 3D model")
        label = tkinter.Label(self.app.master, font="TkFixedFont",
                              anchor="w", justify="left", padx=6, pady=4)
        label.pack(side="top", fill="x", before=self.app)
        return label

    def _text(self):
        pins = self._state.pins
        direction = "reversed" if pins["x-reversed"] else "normal"
        return (f"Tool T{self._state.tool_number}   X direction: {direction}\n"
                f"X motor {pins['x-motor-pos']:8.3f}   "
                f"X program {pins['x-program-pos']:8.3f} (radius)")


class LatheModel:
    CHUCK_RADIUS = 55
    SLIDE_TOP = -65

    def __init__(self, config, state):
        self._config = config
        self._state = state
        self._tip = Capture()
        self._work = Capture()

    def run(self):
        model = Translate([self._headstock(), self._carriage()], -120, 0, 0)
        vismach.main(model, self._tip, self._work, size=330,
                     hud=StatusBar(self._state), lat=-15, lon=0)

    def _headstock(self):
        cfg = self._config
        return Collection([
            Color(DARK_GREY, [Box(-130, -80, -110, -40, 80, 80)]),
            Color(GREY, [CylinderX(-40, self.CHUCK_RADIUS,
                                   0, self.CHUCK_RADIUS)]),
            Color(STOCK_COLOR, [CylinderX(0, cfg.stock_radius,
                                          cfg.stock_length, cfg.stock_radius)]),
            self._work,
        ])

    def _carriage(self):
        cfg = self._config
        slide = Collection([
            Color(DARK_GREY, [Box(-65, cfg.front_tool.y(80), self.SLIDE_TOP - 15,
                                  65, cfg.rear_tool.y(80), self.SLIDE_TOP)]),
            self._tool(cfg.rear_tool, lambda: self._state.rear_active),
            self._tool(cfg.front_tool, lambda: self._state.front_active),
            ActiveTip([self._tip], self._state, cfg),
        ])
        slide = HalTranslate([slide], self._state.pins, "x-motor-pos", 0, 1, 0)
        slide = HalTranslate([slide], self._state.pins, "z-motor-pos", 1, 0, 0)
        return Translate([slide], -cfg.chuck_face_z, 0, 0)

    def _tool(self, tool, is_active):
        x, y = tool.x, tool.y
        insert = TriangleXY(x(0), y(0), x(16), y(4), x(4), y(16), -5, 0)
        return Collection([
            ToolInsert([insert], is_active),
            Color(GREY, [
                Box(x(5), y(8), -20, x(25), y(45), -5),
                Box(x(5), y(35), self.SLIDE_TOP, x(50), y(75), 5),
            ]),
        ])


if __name__ == "__main__":
    model_config = ModelConfig(os.environ["INI_FILE_NAME"])
    LatheModel(model_config, MachineState(model_config)).run()
