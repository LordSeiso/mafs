# mafs

**Mathe-Symbole, Kürzel und Diagramme für Windows** – gemacht fürs Mitschreiben in der Uni (OneNote, Word, Google Docs, …).

mafs ist ein kleines Fenster, das immer im Vordergrund bleibt, aber nie den Fokus klaut: Klick auf eine Kachel, und das Symbol landet genau da, wo du gerade schreibst.

## Download

👉 **[Neueste Version herunterladen](../../releases/latest)**

| Datei | für |
|---|---|
| `mafs-…-Windows-x64.zip` | normale Windows-PCs und Laptops (Intel/AMD) |
| `mafs-…-Windows-ARM.zip` | Windows auf ARM (z. B. Surface mit Snapdragon) |

ZIP entpacken → `mafs.exe` starten. Beim ersten Start warnt Windows evtl. („unbekannter Herausgeber“) → *Weitere Informationen* → *Trotzdem ausführen*.
mafs aktualisiert sich danach selbst (der •••-Knopf leuchtet, wenn ein Update da ist).

## Was mafs kann

**Symbole & Verlauf**
- Kacheln für alles, was du kopierst, plus Mathe-Symbole; Suche mit deutschen Namen („element“, „reelle zahlen“, „pfeil“)
- Kopiertes mit Hoch-/Tiefstellung bleibt beim Wiedereinfügen in OneNote formatiert

**Kürzel beim Tippen – in jedem Programm**

| tippen | ergibt |
|---|---|
| `/in` `/R` `/N` `/sub` `/cup` `/alpha` | ∈ ℝ ℕ ⊆ ∪ α |
| `x_1` `a_(n+1)` `x^2` `f^-1` | x₁ aₙ₊₁ x² f⁻¹ |
| `2/3` + Leertaste, `4_` | ⅔, 4̲ |
| `=>` `<=>` `==>` | ⇒ ⇔ ⟹ |
| `=>(Def. 2.28)` | ⇒ mit „Def. 2.28“ darüber (OneNote: als Formel) |

**Ansichten (•••-Menü)** – jeweils als Bild einfügbar
- **Koordinatensystem:** Funktionen, Kurven wie `x²+y²=4`, Nullstellen/Extrema/Wendepunkte, Flächen, Umkehrfunktion, injektiv/surjektiv, Zoomen & Verschieben
- **Venn-Diagramme:** Ausdruck tippen oder Flächen anklicken, eigene Mengennamen
- **Relationsdiagramm:** Pfeildiagramme, Eigenschaften (reflexiv, transitiv, injektiv …), Funktionsvorschriften, Verkettungen A → B → C → …, **Äquivalenzrelationen** mit Klassen (auch auf ℝ, ℤ, ℕ)
- **Wahrheitstabellen:** mit Teilausdrücken, Tautologie-Check und Äquivalenz-Vergleich
- **Geometrie:** Polygone mit Seiten, Winkeln und eigenen Vorgaben (z. B. 3 × 60° → gleichseitig)

## Selbst bauen

Python 3.13+ mit `customtkinter pyperclip pystray pillow pyinstaller`:

```
python release.py            # baut ARM + x64 und packt sie nach release/
python release.py --publish  # zusätzlich als GitHub-Release hochladen (gh)
```

Lizenz: MIT
