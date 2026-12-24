"""Presentation for the canonical Mermaid diagrams (copy and edges stay in .mmd).

All views share a 1240px canvas, 208 × 72 nodes and orthogonal arrow lanes.
Routes specify ports and bends so ownership boundaries remain easy to follow.
"""

from dataclasses import dataclass, field


Point = tuple[float, float]
Port = tuple[str, float]
ACCESS = 'var(--ui-chart-app)'
CONTROL = 'var(--ui-chart-capability)'
WORKER = 'var(--ui-chart-quality)'
RESOURCE = 'var(--ui-chart-infra)'


@dataclass(frozen=True)
class Route:
    start: Port = ('right', 0)
    end: Port = ('left', 0)
    via: tuple[Point, ...] = ()
    label: Point | None = None
    label_width: int = 96
    label_side: str | None = None


@dataclass(frozen=True)
class Layout:
    positions: dict[str, Point]
    kinds: dict[str, str]
    routes: dict[tuple[str, str], Route] = field(default_factory=dict)


LAYOUTS = {
    'platform-topology.mmd': Layout(
        positions={
            'Browser': (140, 60), 'Agent': (440, 60), 'DB': (780, 60), 'Build': (1100, 60),
            'Source': (140, 220), 'Controller': (620, 220), 'External': (1100, 220),
            'WorkerA': (460, 380), 'WorkerB': (780, 380),
            'Devices': (460, 540), 'Suite': (780, 540),
        },
        kinds={
            'Browser': ACCESS, 'Agent': ACCESS, 'Controller': CONTROL,
            'WorkerA': WORKER, 'WorkerB': WORKER,
        },
        routes={
            ('Browser', 'Controller'): Route(('bottom', 0), ('top', -80),
                                            ((140, 140), (540, 140)), (325, 140), 180),
            ('Agent', 'Controller'): Route(('bottom', 0), ('top', 0),
                                          ((440, 112), (620, 112)), (610, 112), 140, 'above'),
            ('Controller', 'DB'): Route(('top', 64), ('bottom', 0), ((684, 128), (780, 128))),
            ('Controller', 'WorkerA'): Route(('bottom', -24), ('top', 28),
                                            ((596, 312), (488, 312)), (550, 312), 120),
            ('Controller', 'WorkerB'): Route(('bottom', 24), ('top', -28),
                                            ((644, 312), (752, 312)), (688, 312), 120),
            ('WorkerA', 'Controller'): Route(('top', -28), ('left', 0),
                                            ((432, 220),), (432, 277), 120),
            ('WorkerB', 'Controller'): Route(('top', 28), ('right', 0),
                                            ((808, 220),), (808, 277), 120),
            ('Source', 'WorkerA'): Route(('bottom', 0), ('left', 0), ((140, 380),), (250, 380)),
            ('WorkerA', 'Devices'): Route(('bottom', 0), ('top', 0), label=(460, 460), label_width=120),
            ('WorkerB', 'Devices'): Route(('right', 18), ('bottom', 0),
                                         ((934, 398), (934, 600), (460, 600)), (934, 500), 120),
            ('WorkerA', 'Suite'): Route(('right', 18), ('left', 0), ((650, 398), (650, 540))),
            ('WorkerB', 'Suite'): Route(('bottom', 0), ('top', 0)),
            ('Controller', 'Build'): Route(('right', -20), ('left', 0),
                                          ((940, 200), (940, 60)), (940, 128), 130),
            ('Controller', 'External'): Route(('right', 18), ('left', 18)),
        },
    ),
    'usbip-topology.mmd': Layout(
        positions={
            'DevSrc': (140, 260), 'WinSrc': (460, 68), 'LinuxSrc': (460, 452),
            'Ctrl': (460, 260), 'Worker': (780, 260),
            'DevWorker': (1100, 260), 'Tools': (1100, 452),
        },
        kinds={'Ctrl': CONTROL, 'Worker': WORKER, 'Tools': WORKER},
        routes={
            ('DevSrc', 'WinSrc'): Route(('top', 0), ('left', 0), ((140, 68),), (140, 164)),
            ('DevSrc', 'LinuxSrc'): Route(('bottom', 0), ('left', 0), ((140, 452),), (140, 356)),
            ('WinSrc', 'Worker'): Route(('right', 0), ('top', 0), ((780, 68),), (690, 68), 130),
            ('LinuxSrc', 'Worker'): Route(('right', 0), ('bottom', 0), ((780, 452),), (690, 452), 130),
            ('Ctrl', 'WinSrc'): Route(('top', 0), ('bottom', 0), label=(460, 164), label_width=130),
            ('Ctrl', 'LinuxSrc'): Route(('bottom', 0), ('top', 0), label=(460, 356), label_width=130),
            ('Ctrl', 'Worker'): Route(('right', -18), ('left', -18),
                                      label=(620, 242), label_width=100, label_side='above'),
            ('Worker', 'Ctrl'): Route(('left', 18), ('right', 18),
                                      label=(620, 278), label_width=100, label_side='below'),
            ('Worker', 'DevWorker'): Route(label=(940, 260)),
            ('DevWorker', 'Tools'): Route(('bottom', 0), ('top', 0), label=(1100, 356), label_width=150),
        },
    ),
    'aoa-topology.mmd': Layout(
        positions={
            'Browser': (140, 68), 'Ctrl': (460, 68), 'Store': (780, 68),
            'Worker': (460, 260), 'Acc': (780, 260), 'Dev': (1100, 260), 'Adb': (1100, 452),
        },
        kinds={'Browser': ACCESS, 'Ctrl': CONTROL, 'Worker': WORKER, 'Acc': WORKER},
        routes={
            ('Browser', 'Ctrl'): Route(label=(300, 68), label_width=104),
            ('Ctrl', 'Store'): Route(),
            ('Ctrl', 'Worker'): Route(('bottom', -64), ('top', -64), label=(396, 164), label_width=100),
            ('Worker', 'Ctrl'): Route(('top', 64), ('bottom', 64), label=(524, 164), label_width=100),
            ('Worker', 'Acc'): Route(label=(620, 260), label_width=100),
            ('Acc', 'Dev'): Route(label=(940, 260)),
            ('Worker', 'Adb'): Route(('bottom', 0), ('left', 0), ((460, 452),), (720, 452), 180),
            ('Dev', 'Adb'): Route(('bottom', 0), ('top', 0), label=(1100, 356), label_width=160),
        },
    ),
    'firmware-topology.mmd': Layout(
        positions={
            'Browser': (140, 68), 'Ctrl': (460, 68), 'Worker': (780, 68), 'Loader': (1100, 68),
            'Gsi': (140, 260), 'AoaRec': (780, 260), 'Dev': (1100, 260),
            'Boot': (140, 452), 'SourceHost': (460, 452), 'SourceDev': (780, 452),
        },
        kinds={
            'Browser': ACCESS, 'Ctrl': CONTROL, 'Worker': WORKER, 'Loader': WORKER,
            'Gsi': WORKER, 'AoaRec': WORKER, 'Boot': WORKER,
        },
        routes={
            ('Browser', 'Ctrl'): Route(label=(300, 68), label_width=100),
            ('Ctrl', 'Worker'): Route(('right', -18), ('left', -18),
                                      label=(620, 50), label_width=100, label_side='above'),
            ('Worker', 'Ctrl'): Route(('left', 18), ('right', 18),
                                      label=(620, 86), label_width=100, label_side='below'),
            ('Worker', 'Loader'): Route(label=(940, 68), label_width=100),
            ('Loader', 'Dev'): Route(('bottom', 0), ('top', 0), label=(1100, 164)),
            ('Worker', 'AoaRec'): Route(('bottom', 0), ('top', 0), label=(780, 164), label_width=150),
            ('AoaRec', 'Dev'): Route(label=(940, 260)),
            ('Ctrl', 'Gsi'): Route(('left', 52), ('top', 0), ((140, 120),), (240, 120), 120),
            ('Gsi', 'Boot'): Route(('bottom', 0), ('top', 0), label=(240, 356), label_width=100),
            ('Boot', 'Dev'): Route(('bottom', 0), ('bottom', 0),
                                   ((140, 540), (940, 540), (940, 380), (1100, 380)),
                                   (940, 480), 100),
            ('Ctrl', 'SourceHost'): Route(('bottom', -64), ('top', -64),
                                         label=(396, 240), label_width=106),
            ('SourceHost', 'Ctrl'): Route(('top', 64), ('bottom', 64), label=(524, 340)),
            ('SourceHost', 'SourceDev'): Route(label=(620, 452)),
        },
    ),
    'test-flow-topology.mmd': Layout(
        positions={
            'Request': (140, 68), 'Gate': (460, 68), 'Job': (780, 68), 'Worker': (1100, 68),
            'Diagnosis': (140, 220), 'Report': (460, 220), 'Evidence': (780, 220), 'Device': (1100, 220),
            'Boot': (140, 372), 'Gsi': (460, 372), 'Recover': (780, 372), 'Build': (1100, 372),
            'Wifi': (140, 524), 'Clean': (500, 524),
        },
        kinds={'Request': ACCESS, 'Gate': CONTROL, 'Job': CONTROL, 'Worker': WORKER,
               'Diagnosis': ACCESS, 'Build': CONTROL, 'Clean': CONTROL,
               'Recover': WORKER, 'Gsi': WORKER, 'Boot': WORKER, 'Wifi': WORKER},
        routes={
            ('Request', 'Gate'): Route(label=(300, 68), label_width=100),
            ('Gate', 'Job'): Route(label=(620, 68), label_width=100),
            ('Job', 'Worker'): Route(('right', -18), ('left', -18),
                                     label=(940, 50), label_width=100, label_side='above'),
            ('Worker', 'Job'): Route(('left', 18), ('right', 18),
                                     label=(940, 86), label_width=100, label_side='below'),
            ('Worker', 'Device'): Route(('bottom', 0), ('top', 0),
                                        label=(1100, 144), label_width=100, label_side='right'),
            ('Worker', 'Evidence'): Route(('bottom', -80), ('top', 0),
                                          ((1020, 144), (780, 144)), (900, 144), 180),
            ('Evidence', 'Report'): Route(('left', 0), ('right', 0), label=(620, 220), label_width=100),
            ('Report', 'Diagnosis'): Route(('left', 0), ('right', 0), label=(300, 220), label_width=100),
            ('Worker', 'Build'): Route(('right', 0), ('right', 0),
                                       ((1220, 68), (1220, 372)), (1220, 300), 100, 'left'),
            ('Build', 'Recover'): Route(('left', 0), ('right', 0), label=(940, 372), label_width=110),
            ('Recover', 'Gsi'): Route(('left', 0), ('right', 0), label=(620, 372), label_width=100),
            ('Gsi', 'Boot'): Route(('left', 0), ('right', 0), label=(300, 372), label_width=100),
            ('Boot', 'Wifi'): Route(('bottom', 0), ('top', 0), label=(140, 448), label_width=100),
            ('Wifi', 'Clean'): Route(label=(320, 524), label_width=140),
        },
    ),
    'agent-analysis-topology.mmd': Layout(
        positions={
            'Chat': (140, 68), 'Planner': (460, 68), 'Guard': (780, 68), 'Run': (1100, 68),
            'Evidence': (1100, 260), 'Collect': (780, 260), 'References': (460, 260), 'Partner': (140, 260),
            'Knowledge': (1100, 452),
            'Review': (780, 452), 'Monitor': (460, 452), 'Reply': (140, 452),
            'Index': (1100, 580), 'PublicCDD': (780, 580), 'Report': (460, 580), 'Image': (140, 580),
        },
        kinds={
            'Chat': ACCESS, 'Planner': ACCESS, 'Guard': CONTROL, 'Run': CONTROL,
            'Collect': WORKER, 'Review': ACCESS, 'Monitor': CONTROL, 'Reply': ACCESS,
            'Index': CONTROL, 'PublicCDD': RESOURCE, 'Report': RESOURCE, 'Image': ACCESS,
        },
        routes={
            ('Chat', 'Planner'): Route(label=(300, 68)),
            ('Planner', 'Guard'): Route(label=(620, 68)),
            ('Guard', 'Run'): Route(label=(940, 68), label_width=100),
            ('Run', 'Collect'): Route(('bottom', 0), ('top', 0),
                                        ((1100, 164), (780, 164)), (950, 164), 160),
            ('Evidence', 'Collect'): Route(('left', 0), ('right', 0), label=(940, 260)),
            ('References', 'Collect'): Route(label=(620, 260)),
            ('Collect', 'Review'): Route(('bottom', 0), ('top', 0), label=(780, 356), label_width=150),
            ('Knowledge', 'Review'): Route(('left', 0), ('right', 0), label=(940, 452), label_width=100),
            ('Review', 'Monitor'): Route(('left', 0), ('right', 0), label=(620, 452), label_width=100),
            ('Planner', 'Monitor'): Route(('bottom', 0), ('top', 0),
                                         ((460, 164), (300, 164), (300, 384), (460, 384)), (300, 300)),
            ('Index', 'Knowledge'): Route(('top', 0), ('bottom', 0), label=(1100, 516), label_width=105),
            ('Knowledge', 'PublicCDD'): Route(('bottom', -45), ('top', 0),
                                                ((1055, 510), (780, 510)), (940, 510), 120, 'above'),
            ('Chat', 'Image'): Route(('left', -15), ('left', -15),
                                     ((20, 53), (20, 565)), (20, 355), 90),
            ('PublicCDD', 'Image'): Route(('top', -40), ('top', 0),
                                           ((740, 529), (140, 529)), (300, 529)),
            ('PublicCDD', 'Report'): Route(('left', 0), ('right', 0), label=(620, 580)),
            ('Chat', 'Partner'): Route(('bottom', 0), ('top', 0), label=(140, 164)),
            ('Monitor', 'Reply'): Route(('left', 0), ('right', 0), label=(300, 452)),
        },
    ),
    'identity-topology.mmd': Layout(
        positions={
            'Login': (140, 68), 'Identity': (620, 68), 'Machine': (1100, 68),
            'Permission': (140, 260), 'Business': (620, 260), 'Session': (1100, 260),
            'Private': (140, 452), 'Public': (620, 452), 'Jobs': (1100, 452),
        },
        kinds={'Login': ACCESS, 'Identity': CONTROL, 'Machine': WORKER,
               'Permission': ACCESS, 'Business': CONTROL, 'Session': CONTROL, 'Jobs': WORKER},
        routes={
            ('Login', 'Identity'): Route(label=(380, 68)),
            ('Machine', 'Identity'): Route(('left', 0), ('right', 0), label=(860, 68)),
            ('Identity', 'Permission'): Route(('bottom', -60), ('top', 0),
                                               ((560, 164), (140, 164)), (350, 164)),
            ('Identity', 'Session'): Route(('bottom', 60), ('top', 0),
                                            ((680, 164), (1100, 164)), (890, 164)),
            ('Permission', 'Business'): Route(label=(380, 260)),
            ('Session', 'Business'): Route(('left', 0), ('right', 0), label=(860, 260)),
            ('Business', 'Private'): Route(('bottom', -60), ('top', 0),
                                            ((560, 356), (140, 356)), (350, 356)),
            ('Business', 'Public'): Route(('bottom', 0), ('top', 0), label=(620, 356), label_width=48),
            ('Business', 'Jobs'): Route(('bottom', 60), ('top', 0),
                                         ((680, 356), (1100, 356)), (890, 356)),
        },
    ),
    'knowledge-assistant-topology.mmd': Layout(
        positions={
            'Private': (140, 68), 'Public': (620, 68), 'External': (1100, 68),
            'Build': (140, 260), 'Retrieve': (620, 260), 'Assistant': (1100, 260),
            'Index': (140, 452), 'Evidence': (620, 452), 'Answer': (1100, 452),
        },
        kinds={'Private': ACCESS, 'Build': CONTROL, 'Retrieve': CONTROL,
               'Assistant': ACCESS, 'Index': CONTROL, 'Evidence': CONTROL},
        routes={
            ('Private', 'Build'): Route(('bottom', 0), ('top', 0), label=(140, 164)),
            ('Public', 'Build'): Route(('bottom', -60), ('top', 60),
                                       ((560, 164), (200, 164)), (380, 164)),
            ('External', 'Retrieve'): Route(('bottom', 0), ('top', 60),
                                            ((1100, 164), (680, 164)), (890, 164)),
            ('Build', 'Index'): Route(('bottom', 0), ('top', 0), label=(140, 356)),
            ('Index', 'Retrieve'): Route(('right', 0), ('left', 0),
                                         ((380, 452), (380, 260)), (380, 356)),
            ('Assistant', 'Retrieve'): Route(('left', 0), ('right', 0), label=(860, 260)),
            ('Retrieve', 'Evidence'): Route(('bottom', 0), ('top', 0), label=(620, 356)),
            ('Evidence', 'Answer'): Route(label=(860, 452)),
        },
    ),
}
