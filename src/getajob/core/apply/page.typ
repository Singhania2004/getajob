// One column, real headings and lists, nothing in tables, headers or footers: hiring software
// reads it top to bottom. All text arrives as data, so it can never act as markup.
#let d = json(bytes(sys.inputs.data))
#set document(title: d.title, author: d.author)
#set page(paper: "a4", margin: (x: 1.5cm, y: 1.2cm))
#set text(font: ("Lora", "Libertinus Serif"), size: d.size * 1pt, hyphenate: false)
#set par(leading: 0.5em, spacing: 0.55em)
#set list(indent: 0.9em, body-indent: 0.6em, spacing: 0.5em)
#show heading.where(level: 1): it => align(center, text(size: 1.45em, it.body))
#show heading.where(level: 2): it => block(above: 0.95em, below: 0.6em, width: 100%, {
  text(size: 1em, upper(it.body))
  v(-0.55em)
  line(length: 100%, stroke: 0.5pt + luma(110))
})

#let run(r) = {
  let words = r.text.split("\n").join(linebreak())
  let body = if r.bold { strong(words) } else { words }
  if r.url == none { body } else { link(r.url, underline(text(fill: rgb("#1a4fa3"), body))) }
}
#let runs(b) = b.runs.map(run).join()

#for b in d.blocks {
  if b.kind == "name" { heading(level: 1, runs(b)) }
  else if b.kind == "h" { heading(level: 2, runs(b)) }
  else if b.kind == "contact" { align(center, runs(b)) }
  else if b.kind == "row" {
    block(above: 0.8em, below: 0.55em, width: 100%, runs(b) + if b.right != "" { h(1fr) + strong(b.right) })
  }
  else if b.kind == "list" { list(..b.items.map(runs)) }
  else if b.kind == "para" { block(above: 1.1em, runs(b)) }
  else { par(runs(b)) }
}
