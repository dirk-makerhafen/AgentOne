---
type: konzept
status: entwurf
updated: 2026-12-09
tags: [workflow, format, markdown, yaml, promises, entwurf]
---

# Workflow-Format — `workflow.md`

> **Status: Entwurf.** Es gibt noch keinen Code. Diese Datei beschreibt, wie
> ein Workflow aussieht und wie er sich verhält. Die Task-Definition steht
> in `08-task-format.md`.

## 1. Ziel

Ein **Workflow** ist ein gerichteter Graph von Task-Aufrufen. Er beschreibt
nur:

- welche Schritte es gibt,
- wie sie über Ein- und Ausgaben zusammenhängen,
- welche Ergebnisse der Workflow nach außen gibt.

Die fachliche Arbeit steckt in den Tasks. Der Workflow ist Datenfluss, kein
Programm.

## 2. Datei und Aufbau

```text
workflows/
  timeline/
    ingest_raw_files/
      workflow.md
    summary_create/
      task.md
```

- `workflow.md` besteht aus Frontmatter und Body.
- Frontmatter: Metadaten, Ein- und Ausgaben.
- Body: Prosa und **genau ein** YAML-Block mit `steps`.
- Ein Ordner enthält `task.md` **oder** `workflow.md`, nicht beides.
- Workflow-ID = `<domain>/<name>`, z. B. `timeline/ingest_raw_files`.

Der Body ist bewusst Markdown: Die Datei bleibt in Obsidian lesbar, die
Beschreibung steht neben dem Graphen, und die GUI kann den YAML-Block als
Formular bearbeiten.

### Warum eine Liste und keine Map?

`steps` ist eine geordnete Liste mit `id`, kein Mapping mit der ID als Key.

- YAML-Sequenzen sind explizit geordnet, Mappings laut Spec nicht.
- Doppelte `id` sind sichtbar und validierbar. Doppelte Mapping-Keys sind
  ungültiges YAML, werden von manchen Loadern aber still überschrieben.
- Die GUI bearbeitet natürlicherweise ein Array von Knoten.
- Später können Gruppen oder verschachtelte Blöcke als weitere Listeneinträge
  dazukommen.
- Die Ausführungsreihenfolge kommt weiterhin aus den Referenzen; die
  Listenreihenfolge ist für Menschen, Fehlermeldungen und die GUI.

## 3. Beispiel: Raw → Timeline

Frontmatter:

```yaml
---
type: workflow
title: Raw-Dateien in Timeline überführen
description: Erstellt für unverlinkte Raw-Dateien Summaries und prüft sie.

inputs:
  limit:
    type: int
    description: Maximale Anzahl Raw-Dateien
    default: 50

outputs:
  summaries:
    type: list[path]
    description: Erzeugte Timeline-Dateien
    from: "{{ steps.create.output }}"
---
```

Body:

````markdown
# Raw-Dateien verarbeiten

Sucht unverlinkte Raw-Dateien, erstellt pro Datei eine Summary und prüft
sie anschließend.

```yaml
steps:
  - id: find
    task: timeline/find_unlinked_raw_files
    inputs:
      limit: "{{ inputs.limit }}"

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"

  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"
    as: summary
    inputs:
      timeline_item: "{{ summary }}"

  - id: report
    task: timeline/report_checks
    inputs:
      results: "{{ steps.verify.output }}"
```
````

Die vier Schritte sind:

| Schritt | Art | Bedeutung |
|---|---|---|
| `find` | Task | liefert eine Liste unverlinkter Raw-Dateien |
| `create` | Fan-out | eine Summary pro Datei |
| `verify` | Fan-out | eine Prüfung pro Summary |
| `report` | Join | ein Bericht über alle Prüfungen |

## 4. Referenzen sind Promises

Das Laufzeitmodell ist das des Frameworks: Jede Referenz auf eine
Schritt-Ausgabe ist ein Future. Der Scheduler startet einen Schritt erst,
wenn alle seine Referenzen aufgelöst sind.

```python
call = llm_query_tool.delay(messages=msgs)
summary = process_summary_task.delay(
    raw_path=path,
    summary_result=call,
)
```

wird zu:

```yaml
steps:
  - id: call
    task: llm/query
    inputs:
      messages: "{{ inputs.messages }}"

  - id: process
    task: timeline/process_summary
    inputs:
      raw_path: "{{ inputs.path }}"
      summary_result: "{{ steps.call.output }}"
```

Es gibt kein `.delay()`. Die Referenz selbst erzeugt die Kante:

- `process` wartet auf `call`.
- Unabhängige Schritte laufen parallel.
- Ein Schritt mit zwei Referenzen wartet auf beide.

### Syntax

| Referenz | Bedeutung |
|---|---|
| `{{ inputs.name }}` | Eingabe des Workflows |
| `{{ steps.id.output }}` | einzige Ausgabe eines Schritts |
| `{{ steps.id.outputs.name }}` | benannte Ausgabe eines Schritts |
| `{{ var }}` | Element einer `map`-Schleife |
| `{{ workspace_root }}` | absoluter Pfad zur Workspace-Wurzel |
| `{{ workflow_dir }}` | absoluter Pfad zum Workflow-Ordner |

### Typen bleiben erhalten

Steht eine Referenz **allein** in einem Wert, wird der Typ übernommen:

```yaml
inputs:
  files: "{{ steps.find.output }}"      # bleibt list[path]
```

Steht sie in einem größeren Text, wird sie interpoliert:

```yaml
inputs:
  label: "Datei {{ raw_file }}"
```

### Ausdrücke in `when`

Nur `when` kennt Vergleiche. Der Wert ist ein `{{ ... }}`-Ausdruck, der zu
einem Boolean ausgewertet wird:

```yaml
when: "{{ steps.check.outputs.status == 'ok' }}"
```

Erlaubt sind:

- Referenzen wie oben,
- `==`, `!=`, `<`, `<=`, `>`, `>=`,
- `and`, `or`, `not` und Klammern,
- Literale: Strings, Zahlen, `true`, `false`, `null`.

Nicht erlaubt sind Arithmetik, Funktionsaufrufe und Zuweisungen. Wer mehr
braucht, macht es in einer Task.

## 5. Fan-out und Join

`map` erwartet eine Liste. Für jedes Element läuft der Schritt einmal. Das
ist die deklarative Form von
`map(lambda raw_file: summary_create(raw_file=raw_file), dateien)`.

```yaml
  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    concurrency: 4
    inputs:
      raw_file: "{{ raw_file }}"
```

- `as` ist Pflicht und benennt das Element (der Parameter der Map-Funktion).
- `concurrency` ist optional und steuert, wie viele Läufe gleichzeitig
  aktiv sein dürfen (siehe unten).
- Die Ausgabe des Schritts wird zur Liste:
  - deklariert die Task `output: path`, ist `steps.create.output` vom Typ
    `list[path]`.
  - deklariert sie `outputs: {issues: list[str]}`, ist
    `steps.create.outputs.issues` vom Typ `list[list[str]]`.
- Eine leere Liste startet null Läufe; die Ausgabe ist eine leere Liste.
- Die Ergebnisliste folgt der **Eingabereihenfolge**, nicht der
  Fertigstellungsreihenfolge: `output[i]` gehört zu `input[i]`.
- Die Liste ist erst vollständig, wenn **alle** Läufe fertig sind. Der
  nachfolgende Schritt wartet also auf den ganzen Stapel. Das ist ein
  Barrier-Join, kein Streaming.

Deshalb heißt das Feld `map` und nicht `for_each`: Es entsteht ein
geordnetes Ergebnis, das downstream gejoint werden kann. `for_each` würde
eine reine Nebenwirkungsschleife ohne Rückgabe suggerieren.

### Reihenfolge und Parallelität

Die Eingabeliste ist die verbindliche Reihenfolge. Sie gilt für den Start
der Läufe **und** für die Ergebnisliste, unabhängig davon, wann einzelne
Läufe fertig werden.

`concurrency` ist eine ganze Zahl ≥ 1 und gilt nur bei `map`:

| Wert | Bedeutung |
|---|---|
| `1` (Default) | streng nacheinander; Lauf `i+1` startet erst, wenn `i` fertig ist |
| `N > 1` | höchstens `N` Läufe gleichzeitig; gestartet wird in Eingabereihenfolge |
| fehlt | wie `1` |

```yaml
  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    concurrency: 4
```

- Auch bei `N > 1` startet kein Lauf `i+1` vor Lauf `i`. Die Reihenfolge
  bleibt also erhalten; nur die Ausführung darf überlappen.
- Die Ergebnisliste ist immer `output[i]` zu `input[i]`.
- Ein Barrier-Join wartet auf alle Läufe, egal wie viele parallel liefen.
- `retry` gilt pro Lauf, nicht für den ganzen Stapel.
- Scheitert ein Lauf endgültig, scheitert der `map`-Schritt. Bei
  `concurrency > 1` dürfen andere Läufe noch zu Ende laufen; die Ausgabe
  des Schritts fehlt.
- Ein boolesches `parallel` gibt es nicht. `concurrency: 1` ist der
  Ausschalter, `concurrency: N` erlaubt zusätzlich die Begrenzung.

### Join

Ein Schritt, der eine Liste als Liste konsumiert, läuft einmal und wartet
auf alle Elemente:

```yaml
  - id: report
    task: timeline/report_checks
    inputs:
      results: "{{ steps.verify.output }}"   # list[str] → ein Lauf
```

Ein Schritt, der ein einzelnes Element erwartet, braucht `map`:

```yaml
  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"    # list[path] → N Läufe
    as: summary
    inputs:
      timeline_item: "{{ summary }}"
```

Ein `list[path]` an einen `path`-Eingang zu übergeben ist ein Typfehler.
Es gibt keine implizite Fan-out-Magie.

v1 wartet immer auf **alle** Elemente. Andere Join-Modi (`any`, `n_of_m`)
kommen später.

### Reihenfolge ohne Datenfluss

`needs` erzeugt eine Kante, ohne einen Wert zu übergeben:

```yaml
  - id: sync
    task: buchhaltung/sync_timeline
    needs: [create]
```

Das ist für Schritte gedacht, die nach einem anderen laufen müssen, dessen
Ausgabe aber nicht brauchen. Reiner Datenfluss würde dort keine Kante
erzeugen.

### Verschachtelung: Subworkflows

Eine `map`-Ebene reicht für die meisten Fälle. Braucht man zwei Ebenen,
wird die innere Schleife ein Subworkflow. Beispiel: pro Tag mehrere
Raw-Dateien verarbeiten.

`workflows/timeline/day_ingest/workflow.md`:

```yaml
inputs:
  day:
    type: str

outputs:
  summaries:
    type: list[path]
    from: "{{ steps.create.output }}"

steps:
  - id: find
    task: timeline/find_raw_files
    inputs:
      day: "{{ inputs.day }}"

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"
```

Eltern-Workflow:

```yaml
steps:
  - id: days
    workflow: timeline/day_ingest
    map: "{{ inputs.days }}"
    as: day
    inputs:
      day: "{{ day }}"
```

Die äußere `map` startet pro Tag einen Subworkflow-Run; darin läuft die
innere `map` pro Datei. Vorteile:

- Der Scope bleibt eindeutig: `day` gilt außen, `raw_file` innen.
- Die GUI kann in jeden Subworkflow-Run hineinschauen.
- Der Tages-Workflow ist wiederverwendbar.

Der Preis: eine zusätzliche Datei, und die Ausgabe ist verschachtelt
(`steps.days.outputs.summaries` ist `list[list[path]]`). Wenn man eine
flache Liste braucht, kommt später ein `flatten`-Schritt oder eine Option.

Die Alternative wäre eine `steps`-Liste innerhalb eines `map`-Schritts.
Das spart eine Datei, macht aber Scoping, IDs, Fehlermeldungen und die GUI
deutlich komplexer. Für v1 reichen Subworkflows.

## 6. Schritte

| Feld | Pflicht | Bedeutung |
|---|---|---|
| `id` | ja | eindeutig im Workflow; `[a-z][a-z0-9_]*` |
| `task` | eins von drei | Task-ID |
| `workflow` | eins von drei | Subworkflow-ID |
| `gate` | eins von drei | menschlicher Prüfschritt |
| `inputs` | nein | Map aus Literalen und Referenzen |
| `map` | nein | Referenz auf eine Liste |
| `as` | bei `map` | Name des Elements |
| `concurrency` | nein | nur `map`; ganze Zahl ≥ 1, Default 1 |
| `needs` | nein | Liste von Schritt-IDs |
| `when` | nein | boolescher Ausdruck |
| `retry` | nein | Versuche und Verzögerung |
| `on_error` | nein | `fail` / `continue` |

`task`, `workflow` und `gate` schließen sich aus. Ein Subworkflow benutzt
dieselbe Ein-/Ausgabensyntax:

```yaml
  - id: day
    workflow: timeline/day_summary
    inputs:
      date: "{{ item.date }}"
```

### Workflow-Vorgaben

`defaults` gilt für alle Schritte; ein Schritt kann es überschreiben:

```yaml
defaults:
  retry:
    attempts: 2
    delay: 10
  on_error: fail

steps:
  - id: sync
    task: buchhaltung/sync_timeline
    retry:
      attempts: 3
    on_error: continue
```

- `retry.attempts` ist die Gesamtzahl der Versuche inklusive des ersten.
  Default ist `1` (kein Retry).
- `retry.delay` sind Sekunden zwischen den Versuchen. Default ist `0`.
- `on_error: fail` lässt den Workflow scheitern (Default).
- `on_error: continue` markiert den Schritt als fehlgeschlagen, lässt den
  Workflow aber weiterlaufen. Abhängige Schritte, die seine Ausgaben
  brauchen, werden übersprungen.

## 7. Ein- und Ausgaben

### Eingaben

`inputs` funktioniert wie bei Tasks: Map, jeder Eintrag mit `type`,
`description` und optional `default`. Typen und reservierte Namen sind in
`08-task-format.md` definiert (`workspace_root`, `workflow_dir`).

### Ausgaben

Ein Workflow hat immer **benannte** Ausgaben. Es gibt kein stdout, aus dem
ein einzelner Wert gelesen werden könnte. Jede Ausgabe bindet eine
Referenz:

```yaml
outputs:
  summaries:
    type: list[path]
    description: Erzeugte Timeline-Dateien
    from: "{{ steps.create.output }}"
```

- `type` und `description` wie bei Tasks.
- `from` ist Pflicht und muss zum Typ passen.
- Ohne `outputs` liefert der Workflow ein leeres Ergebnis.

Ein Workflow mit einer einzigen Ausgabe benutzt trotzdem `outputs`:

```yaml
outputs:
  summary:
    type: path
    from: "{{ steps.create.output }}"
```

## 8. Ausführung und Fehler

Vor dem Start prüft der Runner:

- jede `id` ist eindeutig,
- genau eines von `task`, `workflow` oder `gate` ist gesetzt,
- alle Referenzen zeigen auf existierende Schritte oder Eingaben,
- der Graph ist zyklusfrei,
- `map` hat `as`,
- `concurrency` ist eine ganze Zahl ≥ 1 und nur bei `map` gesetzt,
- `when` ist ein boolescher Ausdruck,
- ein Gate hat mindestens eine Aktion und eindeutige Aktions-IDs,
- die Typen passen zusammen,
- `from` jeder Workflow-Ausgabe ist gültig.

Zur Laufzeit:

- Ein Schritt startet, sobald alle Referenzen und `needs` erfüllt sind.
- Unabhängige Schritte laufen parallel.
- `map` startet seine Läufe in Eingabereihenfolge und höchstens
  `concurrency` gleichzeitig. Die Ergebnisse bleiben in Eingabereihenfolge.
- Ist `when` falsch, wird der Schritt `skipped`. Seine Ausgaben fehlen;
  abhängige Schritte werden übersprungen.
- `retry` wiederholt einen fehlgeschlagenen Schritt bis zu `attempts` Mal,
  bevor er endgültig als fehlgeschlagen gilt.
- Schlägt ein Schritt fehl, starten seine abhängigen Schritte nicht
  (`blocked`); unabhängige Zweige laufen weiter.
- Mit `on_error: continue` scheitert der Workflow nicht an diesem Schritt.
  Seine Ausgaben fehlen trotzdem.
- Der Workflow endet `failed`, wenn ein Schritt ohne `on_error: continue`
  fehlgeschlagen ist. Ausgaben, die auf fehlgeschlagene Schritte verweisen,
  fehlen.
- Es gibt kein Rollback. Geschriebene Artefakte bleiben liegen; Aufräumen
  ist eine eigene Task oder ein späterer Lauf.

Die Zustände entsprechen `01-modell.md`: `queued`, `running`, `waiting`,
`succeeded`, `failed`, `skipped`, `cancelled`.

### Menschliche Gates

Ein Gate ist **immer ein Mensch**. Eine Prüfung durch ein LLM ist kein
Gate, sondern eine normale Task vom Typ `prompt` oder `agent`. Sie liefert
ein Ergebnis, und `when` entscheidet damit weiter. Dafür braucht es keine
neue Syntax:

```yaml
steps:
  - id: process
    task: buchhaltung/process_entry

  - id: check
    task: buchhaltung/check_entry
    inputs:
      entry: "{{ steps.process.output }}"

  - id: book
    task: buchhaltung/book_entry
    needs: [check]
    when: "{{ steps.check.outputs.decision == 'approve' }}"
```

`check_entry` ist eine gewöhnliche Task mit `outputs.decision` (z. B.
`outputs: {decision: {type: str}}`). Die Prüfung ist damit automatisierbar,
protokollierbar und wiederholbar. Ein `enum` für `decision` ist erst
später Teil der Validierung (D13); v1 vergleicht den String.

Ein Gate dagegen hält den Run in `waiting`, bis ein Mensch entscheidet.
Die Aktionen sind frei definierbar; es gibt kein festes `approve`/`reject`:

```yaml
steps:
  - id: process
    task: buchhaltung/process_entry
    inputs:
      entry: "{{ inputs.entry }}"

  - id: review
    gate:
      title: "Beleg {{ inputs.partner }} prüfen"
      assignee: role:office
      instructions: |
        Prüfe Betrag, Partner und Beleg.
        Betrag: {{ inputs.amount }}
      actions:
        - id: approve
          label: "Freigeben"
          description: "Bucht {{ inputs.amount }} an {{ inputs.partner }}."
        - id: reject
          label: "Ablehnen"
          description: "Weist den Beleg zurück."
        - id: clarify
          label: "Rückfrage"
          description: "Fragt bei {{ inputs.partner }} nach."
    inputs:
      partner: "{{ steps.process.outputs.partner }}"
      amount: "{{ steps.process.outputs.amount }}"

  - id: book
    task: buchhaltung/book_entry
    needs: [review]
    when: "{{ steps.review.outputs.decision == 'approve' }}"
    inputs:
      entry: "{{ steps.process.output }}"
```

- Der Run geht in `waiting`, bis ein Mensch eine Aktion wählt.
- `actions` ist eine geordnete Liste. Jede Aktion wird ein Button, in
  dieser Reihenfolge.
- `id` ist Pflicht und eindeutig; es ist zugleich der Wert von `decision`.
- `label` ist der Button-Text, `description` ein optionaler Erklärtext
  darunter oder im Bestätigungsdialog.
- `actions` muss mindestens einen Eintrag haben.
- Das Gate liefert `decision` (die ID der gewählten Aktion) und `comment`
  (`str`, kann leer sein).
- `title`, `instructions`, `label` und `description` dürfen `{{ }}`
  enthalten. Sie werden gegen die **Eingaben des Gates** gerendert.
- Die Eingaben des Gates werden zuerst im Workflow-Scope aufgelöst
  (`{{ steps.process.outputs.partner }}`), danach stehen sie im Gate-Text
  als `{{ inputs.partner }}` zur Verfügung.
- `assignee`, Rollen, Fristen und weitere Aktionen kommen später.
- Ein Gate hat eine `id` und zählt wie ein Schritt im Graphen.

Damit lassen sich auch komplexere Fragen stellen: mehrere Optionen mit
eigenen Texten, und die Beschreibung zeigt die konkreten Werte des Falls.

## 9. Task oder Workflow?

| | Task | Workflow |
|---|---|---|
| Datei | `task.md` | `workflow.md` |
| `type` | `prompt`, `agent`, `script` | `workflow` |
| Body | Prompt, Instruktion oder Shell | Prosa plus YAML-Block |
| Ergebnis | stdout, LLM-Antwort oder Agent-Ergebnis | `outputs` mit `from` |
| Ruft auf | — | Tasks und Subworkflows |
| GUI | Formular für Ein-/Ausgaben | Graph aus Schritten und Kanten |

Ein Workflow ist damit die Komposition; eine Task bleibt die kleinste
ausführbare Einheit.

### Eine API für beides

Es gibt keinen zweiten Einstiegspunkt. `invoke_task` nimmt eine Task- oder
Workflow-ID entgegen und löst sie gegen `workflows/` auf:

```python
result = invoke_task(
    "timeline/ingest_raw_files",
    day="2026-12-09",
)
```

Der Unterschied liegt nur in der Datei: `task.md` führt eine Task aus,
`workflow.md` startet einen Run mit mehreren Schritten. Das Ergebnis bleibt
ein `TaskResult` mit `outputs`. So kann ein Workflow einen anderen Workflow
genauso aufrufen wie eine Task, und der Aufrufer muss die beiden Formen
nicht unterscheiden.

## 10. Was v1 nicht kann

- verschachtelte `map`-Schleifen (dafür Subworkflows),
- andere Join-Modi als „alle abwarten“ (`any`, `n_of_m`),
- Versionierung und Pinning,
- Trigger, Zeitpläne und Run-Speicherung (Aufgabe des Frameworks).

Diese Punkte kommen später, ohne das Grundmodell zu ändern.

## 11. Entschieden

Die früheren offenen Fragen sind beantwortet. Die verbindliche Fassung
steht in `07-entscheidungen.md` (D14).

| Frage | Entscheidung |
|---|---|
| `when` | auch Vergleiche, `and`/`or`/`not`, Literale |
| `retry` / `on_error` | pro Schritt und als Workflow-Vorgabe (`defaults`) |
| `needs` | bleibt für Reihenfolge ohne Datenfluss |
| Verschachtelung | v1 über Subworkflows; echte verschachtelte `map`s später |
| Join | immer alle abwarten; `any`/`n_of_m` später |
| Reihenfolge | `map` startet und liefert in Eingabereihenfolge |
| Parallelität | `concurrency`, Default 1; kein boolesches `parallel` |
| Gates | frei definierbare Aktionen mit `id`, `label`, `description` (D15) |
| Trigger | gehören dem Framework, nicht `workflow.md` |
| Run-Speicher | gehört dem Framework |
| API | ein `invoke_task` für Tasks und Workflows |

## 12. Mapping des Braindumps `ingest_raw_files`

Der Braindump enthält bereits eine Schleife:

```text
files = get_unlinked_raw_files
for f in files:
    summary_create
    summary_doublecheck
```

Als Workflow:

```yaml
steps:
  - id: find
    task: timeline/find_unlinked_raw_files

  - id: create
    task: timeline/summary_create
    map: "{{ steps.find.output }}"
    as: raw_file
    inputs:
      raw_file: "{{ raw_file }}"

  - id: verify
    task: timeline/summary_doublecheck
    map: "{{ steps.create.output }}"
    as: summary
    inputs:
      timeline_item: "{{ summary }}"
```

Das ist die direkte Übersetzung: `for f in files` wird zu `map`; die
beiden Aufrufe im Schleifenkörper werden zu zwei Schritten, und
`verify` wartet über die Referenz auf `create`.
