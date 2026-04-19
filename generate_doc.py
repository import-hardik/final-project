from docx import Document
from docx.shared import Pt, RGBColor, Inches, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
import datetime

doc = Document()

# ── Page margins (narrow to fit more content cleanly)
for section in doc.sections:
    section.top_margin    = Cm(1.8)
    section.bottom_margin = Cm(1.8)
    section.left_margin   = Cm(2.2)
    section.right_margin  = Cm(2.2)

# ── Colour palette
NAVY   = RGBColor(0x1A, 0x1A, 0x2E)
ACCENT = RGBColor(0x16, 0x21, 0x3E)
TEAL   = RGBColor(0x0F, 0x3A, 0x5F)
WHITE  = RGBColor(0xFF, 0xFF, 0xFF)
GRAY   = RGBColor(0x55, 0x55, 0x55)
LIGHT  = RGBColor(0xF0, 0xF4, 0xF8)


def set_cell_bg(cell, hex_color: str):
    tc   = cell._tc
    tcPr = tc.get_or_add_tcPr()
    shd  = OxmlElement('w:shd')
    shd.set(qn('w:val'),   'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'),  hex_color)
    tcPr.append(shd)


def heading(text, size=22, color=NAVY, bold=True, space_before=8, space_after=4, align=WD_ALIGN_PARAGRAPH.LEFT):
    p = doc.add_paragraph()
    p.alignment = align
    p.paragraph_format.space_before = Pt(space_before)
    p.paragraph_format.space_after  = Pt(space_after)
    run = p.add_run(text)
    run.bold      = bold
    run.font.size = Pt(size)
    run.font.color.rgb = color
    return p


def body(text, size=9.5, color=GRAY, space_before=1, space_after=3, bold=False):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(space_before)
    p.paragraph_format.space_after  = Pt(space_after)
    run = p.add_run(text)
    run.font.size      = Pt(size)
    run.font.color.rgb = color
    run.bold           = bold
    return p


def bullet(text, size=9.5, color=GRAY):
    p = doc.add_paragraph(style='List Bullet')
    p.paragraph_format.space_before = Pt(1)
    p.paragraph_format.space_after  = Pt(2)
    run = p.add_run(text)
    run.font.size      = Pt(size)
    run.font.color.rgb = color
    return p


def divider():
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after  = Pt(2)
    pPr  = p._p.get_or_add_pPr()
    pBdr = OxmlElement('w:pBdr')
    bottom = OxmlElement('w:bottom')
    bottom.set(qn('w:val'),   'single')
    bottom.set(qn('w:sz'),    '4')
    bottom.set(qn('w:space'), '1')
    bottom.set(qn('w:color'), '1A1A2E')
    pBdr.append(bottom)
    pPr.append(pBdr)


# ════════════════════════════════════════════════════════
# PAGE 1
# ════════════════════════════════════════════════════════

# ── Hero banner table
banner = doc.add_table(rows=1, cols=1)
banner.alignment = WD_TABLE_ALIGNMENT.CENTER
banner.style     = 'Table Grid'
cell = banner.cell(0, 0)
set_cell_bg(cell, '1A1A2E')
cell.width = Inches(6.3)

cp = cell.paragraphs[0]
cp.alignment = WD_ALIGN_PARAGRAPH.CENTER
cp.paragraph_format.space_before = Pt(14)
cp.paragraph_format.space_after  = Pt(4)
r = cp.add_run('Autonomous ReAct Agent')
r.bold = True; r.font.size = Pt(26); r.font.color.rgb = WHITE

sp = cell.add_paragraph()
sp.alignment = WD_ALIGN_PARAGRAPH.CENTER
sp.paragraph_format.space_before = Pt(2)
sp.paragraph_format.space_after  = Pt(14)
sr = sp.add_run('Self-Healing · Interactive · Network-Aware  |  College Final Project')
sr.font.size = Pt(10); sr.font.color.rgb = RGBColor(0xA8, 0xC4, 0xE0); sr.italic = True

doc.add_paragraph().paragraph_format.space_after = Pt(4)

# ── What Was Built
heading('What Was Built', size=13, space_before=6, space_after=2)
divider()
body(
    'An end-to-end autonomous agent that accepts a plain-English goal, formulates a step-by-step plan, '
    'executes shell commands and file operations, detects failures, and self-heals — all without human '
    'intervention. Built incrementally over five versions, it now supports interactive CLI programs via '
    'a pseudoterminal (pty) and allows human-agent collaborative control of a shared live terminal session.',
    size=9.5
)

# ── Architecture table (4 layers)
heading('Architecture', size=13, space_before=8, space_after=3)
divider()

arch = doc.add_table(rows=5, cols=2)
arch.style = 'Table Grid'
arch.alignment = WD_TABLE_ALIGNMENT.CENTER

headers = [('Layer', 'Role & Components')]
rows_data = [
    ('Orchestrator  (agent.py)',
     'LLM brain (GPT-4o-mini). Streams reasoning token-by-token, issues one tool call per step, '
     'injects planning phase before the loop, and drives the ReAct cycle to completion.'),
    ('Tool Layer  (tools.py)',
     'run_command · run_interactive_command · write_file · read_file · '
     'create_todo · mark_todo · hand_off_to_user · final_answer'),
    ('Execution Backend  (command_runner.py)',
     'InteractiveCommandRunner — a persistent bash session inside a pty via pexpect. '
     'State (env vars, cwd) persists across all tool calls. UUID markers capture exit codes precisely.'),
    ('Self-Healing Loop',
     'Every non-zero exit_code triggers _classify_error → _healing_prompt injected into message history. '
     'Eight error categories (COMMAND_NOT_FOUND, PERMISSION_DENIED, NETWORK_ERROR …) give the LLM '
     'targeted guidance instead of a generic retry message.'),
]

for i, (layer, desc) in enumerate([headers[0]] + rows_data):
    row = arch.rows[i]
    for j, text in enumerate([layer, desc]):
        cell = row.cells[j]
        if i == 0:
            set_cell_bg(cell, '0F3A5F')
            p = cell.paragraphs[0]
            r = p.add_run(text)
            r.bold = True; r.font.size = Pt(9); r.font.color.rgb = WHITE
        else:
            set_cell_bg(cell, 'F0F4F8' if i % 2 == 0 else 'FFFFFF')
            p = cell.paragraphs[0]
            r = p.add_run(text)
            r.font.size = Pt(8.5); r.font.color.rgb = GRAY
            if j == 0:
                r.bold = True; r.font.color.rgb = TEAL
        p.paragraph_format.space_before = Pt(4)
        p.paragraph_format.space_after  = Pt(4)

doc.add_paragraph().paragraph_format.space_after = Pt(2)

# ── Key Features  (two-column feel via a 2-col table)
heading('Key Features', size=13, space_before=6, space_after=3)
divider()

features = [
    ('Planning Phase',        'Pre-loop LLM call generates a numbered plan with IF FAILS branches before any tool is called.'),
    ('Smart Flow Injection',  'flows.txt is keyword-matched per task — only relevant rules enter the system prompt, cutting tokens ~60%.'),
    ('pexpect / pty Backend', 'Programs like sudo, ssh, and custom installers work correctly because the shell runs inside a real terminal.'),
    ('Interactive Tool',      'run_interactive_command accepts expect/respond pairs. Passwords use getpass; unknown values prompt the user live.'),
    ('Collaborative Canvas',  'hand_off_to_user calls pexpect.interact() — the human types freely in the live session, returns with Ctrl+].'),
    ('Session Summarisation', 'After each task, the full exchange is compressed to 3-5 bullets passed as prior context to the next task.'),
]

ft = doc.add_table(rows=3, cols=2)
ft.style = 'Table Grid'
for i, (title, desc) in enumerate(features):
    cell = ft.rows[i // 2].cells[i % 2]
    set_cell_bg(cell, 'F7FAFC')
    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(4)
    p.paragraph_format.space_after  = Pt(4)
    r1 = p.add_run(title + '\n')
    r1.bold = True; r1.font.size = Pt(9); r1.font.color.rgb = TEAL
    r2 = p.add_run(desc)
    r2.font.size = Pt(8.5); r2.font.color.rgb = GRAY

# ── page break
doc.add_page_break()


# ════════════════════════════════════════════════════════
# PAGE 2
# ════════════════════════════════════════════════════════

# ── Version timeline
heading('Version History', size=13, space_before=4, space_after=3)
divider()

versions = [
    ('v1.0', 'Basic Command Runner',
     'subprocess.Popen with live stdout/stderr streaming via OS pipes. Supported mid-flight process kill via process-group signals.'),
    ('v2.0', 'Persistent Shell Session',
     'Replaced ephemeral Popen with a long-running /bin/bash session. UUID marker in stdin detects completion and captures exit code. '
     'cancel_active_command() kills only child processes, preserving the parent shell.'),
    ('v3.0', 'ReAct Agent',
     'Full orchestrator in agent.py with streaming LLM reasoning, tool call dispatch, and self-healing through natural context replay. '
     'tools.py, main.py, and flows.txt added.'),
    ('v4.0', 'Intelligence Upgrade',
     'Environment snapshot, smart flow injection, planning phase (with IF FAILS branches), classified error healing '
     '(8 categories), and session history summarisation to keep cross-task context flat.'),
    ('v5.0', 'Interactive Shell & Collaborative Canvas',
     'command_runner.py fully rewritten using pexpect + pty. run_interactive_command handles mid-execution prompts '
     'with regex expect/respond pairs and getpass for sensitive input. hand_off_to_user gives humans live terminal '
     'control; Ctrl+] returns to the agent.'),
]

vt = doc.add_table(rows=len(versions), cols=3)
vt.style = 'Table Grid'
vt.alignment = WD_TABLE_ALIGNMENT.CENTER

col_widths = [Cm(1.4), Cm(4.2), Cm(10.4)]
for i, (ver, title, desc) in enumerate(versions):
    bg = '1A1A2E' if i == len(versions) - 1 else ('F0F4F8' if i % 2 == 0 else 'FFFFFF')
    txt_color = WHITE if i == len(versions) - 1 else None

    cells = vt.rows[i].cells
    for j, (text, width) in enumerate(zip([ver, title, desc], col_widths)):
        set_cell_bg(cells[j], bg)
        p = cells[j].paragraphs[0]
        p.paragraph_format.space_before = Pt(5)
        p.paragraph_format.space_after  = Pt(5)
        r = p.add_run(text)
        r.font.size = Pt(8.5)
        if txt_color:
            r.font.color.rgb = WHITE
            r.bold = (j < 2)
        else:
            if j == 0:
                r.bold = True; r.font.color.rgb = TEAL
            elif j == 1:
                r.bold = True; r.font.color.rgb = NAVY
            else:
                r.font.color.rgb = GRAY

doc.add_paragraph().paragraph_format.space_after = Pt(4)

# ── Technology stack
heading('Technology Stack', size=13, space_before=6, space_after=3)
divider()

stack = doc.add_table(rows=2, cols=4)
stack.style = 'Table Grid'
stack.alignment = WD_TABLE_ALIGNMENT.CENTER

stack_items = [
    ('LLM', 'GPT-4o-mini\nOpenAI API'),
    ('Shell Backend', 'pexpect 4.9\npty / bash'),
    ('Permissions', 'inquirer 3.4\nCLI prompts'),
    ('Environment', 'python-dotenv\n.env file'),
    ('Error Healing', '8 error categories\nclassified guidance'),
    ('Flows', 'flows.txt\nkeyword-matched rules'),
    ('Session Memory', 'LLM summarisation\n3-5 bullet context'),
    ('Network Analysis', 'tshark / Wireshark\npcap pipeline'),
]

for i, (label, tech) in enumerate(stack_items):
    cell = stack.rows[i // 4].cells[i % 4]
    set_cell_bg(cell, '1A1A2E' if i < 4 else 'F0F4F8')
    p = cell.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(6)
    p.paragraph_format.space_after  = Pt(6)
    r1 = p.add_run(label + '\n')
    r1.bold = True
    r1.font.size = Pt(8)
    r1.font.color.rgb = RGBColor(0xA8, 0xC4, 0xE0) if i < 4 else TEAL
    r2 = p.add_run(tech)
    r2.font.size = Pt(8)
    r2.font.color.rgb = WHITE if i < 4 else GRAY

doc.add_paragraph().paragraph_format.space_after = Pt(4)

# ── How to Run
heading('How to Run', size=13, space_before=6, space_after=3)
divider()

steps_run = [
    'Clone the repository and enter the project directory.',
    'Create a virtual environment:  python3 -m venv venv  &&  source venv/bin/activate',
    'Install dependencies:  pip install -r requirements.txt',
    'Copy .env.example to .env and set your OPENAI_API_KEY.',
    'Launch the agent:  python3 main.py',
    'Type a plain-English task and press Enter. Type  reset  to clear session history, or  exit  to quit.',
]
for s in steps_run:
    bullet(s)

doc.add_paragraph().paragraph_format.space_after = Pt(2)

# ── Footer bar
doc.add_paragraph().paragraph_format.space_after = Pt(6)
footer_tbl = doc.add_table(rows=1, cols=1)
footer_tbl.style = 'Table Grid'
fc = footer_tbl.cell(0, 0)
set_cell_bg(fc, '1A1A2E')
fp = fc.paragraphs[0]
fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
fp.paragraph_format.space_before = Pt(6)
fp.paragraph_format.space_after  = Pt(6)
fr = fp.add_run(f'Autonomous ReAct Agent  ·  Final Project  ·  {datetime.date.today().strftime("%B %Y")}  ·  github.com/import-hardik/final-project')
fr.font.size = Pt(8); fr.font.color.rgb = RGBColor(0xA8, 0xC4, 0xE0)

# ── Save
out = '/Users/hardikverma/playground/Project_College/final_project_doc.docx'
doc.save(out)
print(f'Saved: {out}')
