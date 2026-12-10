
# Task-Format — `task.md`

## 1. Ziel

Eine **Task** ist eine kleine, benannte Einheit mit:

- klaren **Eingaben**,
- einem oder mehreren **Ergebnissen**,
- genau einer **Umsetzung**: `prompt`, `agent` oder `script`.

`invoke_task` liest `task.md`, prüft die Eingaben und ruft die passende
Umsetzung auf. Verkettung, Schleifen und Bedingungen sind **nicht** Teil
einer Task — das ist ein Workflow.

## 2. Verzeichnisstruktur

```text
workflows/
  timeline/
    find_unlinked_raw_files/
      task.md
      get_unlinked_raw_files.py
    summary_create/
      task.md
    summary_lint/
      task.md
      lint_timeline_item.py
```

- Tasks liegen unter `workflows/<domain>/<task>/task.md`.
- Task-ID = `<domain>/<task>`, z. B. `timeline/summary_create`.
- Implementierungsdateien liegen neben `task.md`.
- `aufgaben/` bleibt für menschliche Aufgaben, Prompts und Braindumps.
  Es ist keine Task-Quelle.

`invoke_task("timeline/summary_create")` löst also gegen
`workflows/timeline/summary_create/task.md` auf.

## 3. Die drei Task-Typen

| Typ | Umsetzung | Body | Typischer Einsatz |
|---|---|---|---|
| `prompt` | genau ein LLM-Aufruf, keine Tools | Prompt | Klassifizieren, zusammenfassen, kurze Antworten |
| `agent` | Agent-Session mit Tools | Instruktionen | Dateien lesen/schreiben, recherchieren |
| `script` | Skript als Subprozess | Shell- oder Python-Skript | deterministische Arbeit |

Die Unterscheidung ist bewusst grob. `prompt` ist billig und
vorhersagbar; `agent` darf handeln; `script` ist reproduzierbar.

In allen drei Fällen ist der **Body die Implementierung**:

- `prompt`/`agent`: Prosa, in der `{{eingabe}}` ersetzt wird.
- `script`: ein Shell- oder Python-Skript, das Eingaben als
  Umgebungsvariablen liest.

## 4. Gemeinsames Schema

```yaml
---
type: agent
title: Timeline-Eintrag erstellen          # optional, für UI
description: Erzeugt aus einer Raw-Datei einen Timeline-Eintrag.

inputs:
  raw_file:
    type: path
    description: Pfad zur Raw-Datei
    required: true

output:
  type: path
  description: Pfad des erzeugten Timeline-Eintrags

# oder mehrere benannte Ausgaben:
# outputs:
#   summary:
#     type: path
#   issues:
#     type: list[str]

# optional:
timeout: 300            # Sekunden
cwd: workspace          # workspace (Default) | task
shell: bash             # nur script; bash (Default) | zsh | sh | python3
model: default          # nur prompt/agent
tools: []               # nur agent, leer = Default
---
Body: Prompt, Instruktionen oder Skript.
```

### Feldübersicht

| Feld | Pflicht | Bedeutung |
|---|---|---|
| `type` | ja | `prompt`, `agent` oder `script` |
| `inputs` | nein | Map von Eingaben; leer/fehlend = keine |
| `output` | nein | Eine unbenannte Ausgabe; fehlend = `none` |
| `outputs` | nein | Mehrere benannte Ausgaben; alternativ zu `output` |
| `title` | nein | Kurzer Name für die GUI |
| `description` | nein | Ein Satz für die GUI |
| `timeout` | nein | Standard 300 s |
| `cwd` | nein | Arbeitsverzeichnis; Default `workspace` |
| `model` | nein | Nur `prompt`/`agent` |
| `tools` | nein | Nur `agent`; Allowlist |
| `shell` | nein | Nur `script`; `bash` (Default), `zsh`, `sh`, `python3` |

Höchstens eines von `output` und `outputs` ist erlaubt; beide gleichzeitig
sind ein Fehler. Fehlt beides, ist das Ergebnis leer (`none`).

Ein `call`-Feld gibt es **nicht**. Bei `script` steht der Befehl im Body.

## 5. Eingaben

`inputs` ist **immer eine Map**, auch bei nur einer Eingabe. Das vermeidet
Sonderfälle und macht die GUI einfach.

```yaml
inputs:
  raw_file:
    type: path
    description: Pfad zur Raw-Datei
    required: true
  limit:
    type: int
    description: Maximale Anzahl
    required: false
    default: 50
```

### Typen (v1)

| Typ | Bedeutung | Beispiel |
|---|---|---|
| `str` | Text | `"Hallo"` |
| `path` | Datei-/Ordnerpfad | `raw/…/message.md` |
| `int` | Ganzzahl | `50` |
| `bool` | Wahrheitswert | `true` |
| `list[path]` | Liste von Pfaden | `["a.md", "b.md"]` |
| `list[str]` | Liste von Texten | `["a", "b"]` |
| `json` | beliebiges JSON | `{...}` |

### Reservierte Eingaben

Diese drei Werte sind immer verfügbar und werden **nicht** deklariert:

| Name | Bedeutung |
|---|---|
| `workspace_root` | absoluter Pfad zur Workspace-Wurzel |
| `task_dir` | absoluter Pfad zum Task-Ordner |
| `task_id` | z. B. `timeline/summary_create` |

`workspace_root` kann beim Aufruf überschrieben werden (Tests, andere
Workspaces). Deklariert man einen reservierten Namen trotzdem als Eingabe,
ist das ein Fehler — der Braindump `find_unlinked_raw_files` macht das
noch mit `wiki_root`.

### Pfade

`path`-Werte werden **so übergeben, wie sie angegeben sind**. Relative Pfade
sind relativ zur Workspace-Wurzel, weil alle Task-Typen standardmäßig im
Workspace laufen (`cwd: workspace`). Für Dateien neben `task.md` gibt es
`{{task_dir}}` bzw. `$TASK_DIR`.

## 6. Ausgabe

Eine Task hat entweder **eine unbenannte** Ausgabe (`output`) oder
**mehrere benannte** (`outputs`). Beides gleichzeitig ist ein Fehler.

### Eine Ausgabe

```yaml
output:
  type: list[path]
  description: Raw-Dateien ohne Timeline-Eintrag
```

stdout bzw. LLM-Antwort werden direkt nach `type` geparst.

### Mehrere Ausgaben

```yaml
outputs:
  summary:
    type: path
    description: Erzeugte Timeline-Datei
  issues:
    type: list[str]
    description: Gefundene Probleme; leer = ok
```

Jede Ausgabe hat `type` und `description`. stdout bzw. LLM-Antwort müssen
dann ein **JSON-Objekt mit genau diesen Schlüsseln** sein; jeder Wert wird
nach seinem Typ geparst.

Script:

```bash
python3 "$TASK_DIR/create_summary.py" "$TASK_INPUT_RAW_FILE"
# stdout: {"summary": "timeline/.../x.md", "issues": ["link fehlt"]}
```

Prompt/Agent (am Ende des Bodys):

```text
Antworte ausschließlich mit JSON, ohne Code-Fences:
{"category": "...", "confidence": 0}
```

Alle deklarierten Ausgaben sind Pflicht. Optionale Ausgaben
(`required: false`, Default `null`) sind später möglich.

### Typen

`none`, `str`, `path`, `int`, `bool`, `list[path]`, `list[str]`, `json`.
`none` ist nur bei `output` sinnvoll; benannte Ausgaben brauchen einen
echten Typ.

### Parsing

| Typ | eine Ausgabe (`output`) | benannte Ausgabe (`outputs`) |
|---|---|---|
| `none` | Inhalt egal; nur Erfolg zählt | nicht erlaubt |
| `str` | stdout / LLM-Antwort, getrimmt | JSON-String |
| `path` | getrimmt, als Pfad validiert | JSON-String |
| `int` / `bool` | geparst | JSON-Zahl / JSON-Boolean |
| `list[path]` / `list[str]` | JSON-Array; sonst eine Zeile pro Element | JSON-Array |
| `json` | JSON | JSON |

Bei `outputs` gewinnt immer JSON. Zeilenlisten gibt es nur bei einer
einzelnen Ausgabe.

Bei `prompt` und `agent` sollte der Body mit einer klaren
Rückgabeanweisung enden, z. B.:

```text
Gib am Ende ausschließlich den Pfad der erzeugten Datei aus.
```

`invoke_task` hängt **keine** Rückgabeanweisung automatisch an. Der Body
bleibt vollständig sichtbar und ist allein dafür verantwortlich, was am
Ende ausgegeben wird.

### Rückgabe

```python
result.outputs          # immer dict, z. B. {"summary": Path(...), "issues": [...]}
result.output           # nur bei genau einer Ausgabe; sonst Fehler
```

Bei `output` heißt der Schlüssel in `outputs` `result`. Ohne Ausgabe ist
`outputs` leer und `output` ist `None`.


## 7. Script-Tasks

Der Body ist ein vollständiges Skript. Standardmäßig läuft es mit Bash;
mit `shell: python3` ist der Body Python. Kurze Dinge stehen direkt drin;
alles Längere wird als Datei daneben aufgerufen.

```yaml
---
type: script
title: Timeline-Eintrag linten
inputs:
  timeline_item:
    type: path
    description: Pfad zum Timeline-Eintrag
output:
  type: str
  description: Lint-Ergebnisse
shell: bash
---
python3 "$TASK_DIR/lint_timeline_item.py" "$TASK_INPUT_TIMELINE_ITEM"
```

Ein zweites Beispiel, das nur einen Befehl enthält:

```yaml
---
type: script
output:
  type: list[path]
  description: Raw-Dateien ohne Timeline-Eintrag
---
python3 "$TASK_DIR/get_unlinked_raw_files.py" "$WORKSPACE_ROOT"
```

Kurzes Python direkt im Body:

```yaml
---
type: script
shell: python3
inputs:
  text:
    type: str
    description: Text
output:
  type: str
  description: Großgeschriebener Text
---
import os

print(os.environ["TASK_INPUT_TEXT"].upper())
```

### Regeln

- Der Body wird als Skript ausgeführt, nicht zeilenweise interpretiert.
- `shell` wählt den Interpreter: `bash` (Default), `zsh`, `sh` oder
  `python3`.
- Bei `bash`, `zsh` und `sh` setzt der Runner `-euo pipefail` (bei `sh`
  nur `-eu`). Bei `python3` gibt es keine solchen Flags; Fehler signalisiert
  das Skript über einen Exit-Code ≠ 0.
- Arbeitsverzeichnis: `workspace` (Default, entspricht
  `workspace_root`) oder `task` (`cwd: task`).
- stdout ist das Ergebnis, stderr ist Log.
- Exit-Code ≠ 0 → Task fehlgeschlagen.
- Bei Shell-Interpretern sind Pipes, Redirects, Schleifen und `&&` erlaubt.
  Bei `python3` gilt normales Python.
- Längere Logik gehört in eine Datei neben `task.md` (Python, Shell, was
  passt) und wird aus dem Body aufgerufen.

### Eingaben im Script-Body

Eingaben kommen **nicht** als `{{platzhalter}}`, sondern als
Umgebungsvariablen:

| Variable | Inhalt |
|---|---|
| `TASK_INPUT_<NAME>` | Wert der Eingabe, Name in Großbuchstaben |
| `WORKSPACE_ROOT` | absoluter Pfad zur Workspace-Wurzel |
| `TASK_DIR` | absoluter Pfad zum Task-Ordner |
| `TASK_ID` | z. B. `timeline/summary_create` |

Darstellung der Werte:

| Typ | Darstellung |
|---|---|
| `str`, `path`, `int` | unverändert als Text |
| `bool` | `true` / `false` |
| `list[path]`, `list[str]` | ein Element pro Zeile |
| `json` | JSON-Text |

Bei `shell: python3` liest du sie über `os.environ`:

```python
import os

text = os.environ["TASK_INPUT_TEXT"]
files = os.environ["TASK_INPUT_FILES"].splitlines()
```

Beispiel mit Liste:

```bash
while IFS= read -r file; do
  [ -n "$file" ] && python3 "$TASK_DIR/ingest.py" "$file"
done <<< "$TASK_INPUT_FILES"
```

**Warum keine `{{platzhalter}}` im Script-Body?** In Prosa ist Einsetzen
natürlich; in einem Skript gibt es bereits Variablen und Quoting.
Zwei Mechanismen für dasselbe wären fehleranfällig. So bleibt der Body ein
normales Skript, das man auch allein testen kann.

### Kurzinline oder Datei?

| Situation | Ort |
|---|---|
| Ein Befehl, ein paar Flags | direkt im Body |
| `mkdir`, `cp`, `rm`, kleine Schleife | direkt im Body |
| Argumente parsen, JSON verarbeiten, Tests | Datei daneben |
| Wiederverwendung durch andere Tasks | Datei daneben |

## 8. Prompt- und Agent-Tasks

### `prompt`

```yaml
---
type: prompt
inputs:
  text:
    type: str
    description: Zu klassifizierender Text
output:
  type: str
  description: Eine von fünf Kategorien
---
Klassifiziere den folgenden Text in genau eine Kategorie:
rechnung, anfrage, newsletter, interne_notiz, sonstiges.

{{text}}

Gib nur die Kategorie aus.
```

- Genau ein LLM-Aufruf.
- Keine Tools, kein Dateisystem, keine Session.
- Body wird mit den Eingaben gerendert.

### `agent`

```yaml
---
type: agent
inputs:
  raw_file:
    type: path
    description: Pfad zur Raw-Datei
output:
  type: path
  description: Pfad des neuen Timeline-Eintrags
---
Lies {{raw_file}} und erstelle daraus einen Timeline-Eintrag unter
timeline/<Jahr>/<Monat>/<Tag>/.

Halte dich an die bestehenden Timeline-Konventionen.
Ändere niemals Dateien unter raw/.
Gib am Ende ausschließlich den Pfad der neuen Datei aus.
```

- Agent-Session mit Werkzeugen.
- Arbeitsverzeichnis ist die Workspace-Wurzel.
- Body ist die Instruktion.
- Optional: `model`, `tools`, `max_steps`.
- `tools` ist vorerst die einzige Einschränkung. Explizite Schreibbereiche
  können später dazukommen; bis dahin gelten die Regeln aus den Prompts und
  `regeln.md`.

## 9. `invoke_task`

> **Status: Definition, keine Implementierung.** Es gibt bewusst noch keinen
> Code. Die Umsetzung soll später ein Agent bauen, der die agentone-Harness
> baut. Bis dahin ist dieser Abschnitt die Referenz.

```python
result = invoke_task(
    "timeline/summary_create",
    raw_file="raw/emails/.../message.md",
)
print(result.output)
```

### Signatur

```python
def invoke_task(
    task: str,
    *,
    workspace_root: Path | None = None,
    **inputs,
) -> TaskResult:
    ...
```

- `task`: ID (`timeline/summary_create`) oder Pfad zum Task-Ordner. Der
  Name ist historisch; `invoke_task` löst auch Workflow-IDs gegen
  `workflow.md` auf.
- `workspace_root`: Default ist die Workspace-Wurzel (in der Regel das
  Repo-Verzeichnis).
- `**inputs`: müssen zu den deklarierten Eingaben passen.

### Ablauf

```text
1. task.md finden und Frontmatter + Body laden
2. Schema validieren (type, inputs, output/outputs, Body)
3. Eingaben prüfen: required, Typen, Defaults, unbekannte Namen
4. Body vorbereiten:
   - prompt/agent: {{platzhalter}} rendern
   - script: Body als Skript bereitstellen, Eingaben als Umgebungsvariablen
5. je nach type ausführen:
   - script: Subprozess
   - prompt: ein LLM-Call
   - agent: Agent-Session
6. Ergebnis gemäß `output`/`outputs` parsen und validieren
7. TaskResult zurückgeben
```

### Ergebnis

```python
@dataclass
class TaskResult:
    task: str
    type: str
    ok: bool
    outputs: dict[str, object]
    stdout: str
    stderr: str
    error: str | None
    duration_s: float

    @property
    def output(self) -> object | None:
        ...
```

`outputs` ist immer ein Dict. Bei `output` heißt der einzige Schlüssel
`result`; ohne Ausgabe ist es leer. `output` ist eine Bequemlichkeit für
genau eine Ausgabe und wirft bei mehreren einen Fehler. `stdout`/`stderr`
bleiben für Debugging erhalten. Ein Workflow verkettet
`result.outputs["name"]` mit dem nächsten Task.

## 10. Fehler

| Situation | Verhalten |
|---|---|
| `task.md` fehlt | Fehler vor der Ausführung |
| unbekannter Task-Typ | Fehler vor der Ausführung |
| Pflicht-Eingabe fehlt | Fehler vor der Ausführung |
| unbekannter Platzhalter | Fehler vor der Ausführung |
| `output` und `outputs` gleichzeitig | Fehler vor der Ausführung |
| Ausgabe-Schlüssel fehlt oder ist überzählig | `ok=False` |
| reservierter Name als Eingabe | Fehler vor der Ausführung |
| Script-Exit ≠ 0 | `ok=False`, stderr im Fehler |
| Timeout | `ok=False` |
| Ausgabe nicht parsebar | `ok=False` |
| LLM/Agent liefert nichts | `ok=False` |

Definition-Fehler (fehlende Datei, falsches Schema) dürfen eine Exception
auslösen. Laufzeitfehler landen im `TaskResult`, damit ein Workflow
entscheiden kann.

Bei ungültigem JSON wird **nicht** automatisch nachgefasst. Der Schritt
endet mit `ok=False`. Retries und Reparaturversuche kommen später.

## 11. Validierung

`invoke_task` prüft vor dem Start:

- `type` ist bekannt,
- `inputs` ist eine Map, jeder Eintrag hat `type` und `description`,
- höchstens eines von `output` und `outputs` ist gesetzt; beide zusammen
  sind ein Fehler,
- jede Ausgabe hat einen bekannten Typ,
- `outputs` ist eine nicht-leere Map, jeder Eintrag hat `type` und
  `description`,
- `script` hat einen nicht-leeren Body,
- `prompt`/`agent` haben einen nicht-leeren Body,
- alle `{{platzhalter}}` sind deklariert oder reserviert (nur prompt/agent),
- Pflicht-Eingaben sind vorhanden,
- keine unbekannten Eingaben,
- kein reservierter Name ist deklariert.

`path`-Eingaben werden **nicht** auf Existenz geprüft. Ob eine Datei
vorhanden ist, entscheidet die Task selbst.

Optional später:

- `path`-Ausgaben existieren nach dem Lauf,
- `enum`-Werte,
- `pattern` für Strings.

## 12. Mapping der vorhandenen Braindumps

| Braindump | Kanonischer Typ | Anmerkung |
|---|---|---|
| `find_unlinked_raw_files` | `script` | Body ruft Python auf; Braindump nutzt noch `wiki_root`, reserviert ist `workspace_root` |
| `summary_create` | `agent` | Body ist der Prompt; Output `path` |
| `summary_doublecheck` | `agent` | Input `timeline_item`; Output `str` oder `none` |
| `summary_lint` | `script` | Body ruft `$TASK_DIR/lint_timeline_item.py` auf |
| `daily_summary_create` | `agent` | Input `date`; Output `path` |
| `daily_summary_doublecheck` | `agent` | Input `summary`/`date`; Output `str` |
| `monthly_summary_create` | `agent` | Input `month`; Output `path` |
| `monthly_summary_doublecheck` | `agent` | Input `summary`/`month`; Output `str` |
| `index_files_update` | `script` | vermutlich `create_index_files.py` |
| `index_file_doublecheck` | `agent` | Prüft einen Index; Output Report |
| `ingest_raw_files` | **Workflow** | Braindump enthält eine Schleife, keine Task |
| `ingest_raw_file` | offen | `task.py` wirkt wie ein falsch benanntes `task.md` |

Die Aufteilung ist ein Vorschlag. Besonders `index_files_update` und
`index_file_doublecheck` können auch mehrere Tasks werden.

## 13. Entschieden

Die früheren offenen Fragen sind beantwortet. Die verbindliche Fassung
steht in `07-entscheidungen.md` (D13).

| Frage | Entscheidung |
|---|---|
| `inputs` vs. `input` | nur `inputs` |
| Output-Vertrag automatisch anhängen | nein; der Body enthält die Rückgabeanweisung |
| JSON-Retry | nein; ungültiges JSON → `ok=False` |
| Agent-Guardrails | `tools` reicht vorerst; Schreibbereiche später |
| Pfadauflösung | relativ zur Workspace-Wurzel |
| `path`-Existenz prüfen | nein, nicht standardmäßig |
| Interpreter | `bash`, `zsh`, `sh`, `python3` |
