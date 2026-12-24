// Resume template. Data arrives as JSON through sys.inputs.data, so text from
// the model is always inserted as plain text and can never break the markup.
#let d = json(bytes(sys.inputs.data))
#let paper = sys.inputs.at("paper", default: "us-letter")
#let g(key, default: none) = d.at(key, default: default)

#set document(title: g("name", default: "Resume"))
#set page(paper: paper, margin: (x: 0.6in, y: 0.5in))
#set text(font: ("Libertinus Serif", "New Computer Modern"), size: 10pt, lang: "en")
#set par(justify: false, leading: 0.5em)
#set list(indent: 0.6em, body-indent: 0.4em, spacing: 0.45em)

#let section(title) = {
  v(0.55em)
  text(size: 10.5pt, weight: "bold", tracking: 0.06em, upper(title))
  v(-0.6em)
  line(length: 100%, stroke: 0.5pt + gray)
  v(-0.2em)
}

#align(center)[
  #text(size: 19pt, weight: "bold", g("name", default: ""))
  #if g("headline") != none and g("headline") != "" [ \ #text(size: 10.5pt, g("headline")) ]
  #if g("contact", default: ()).len() > 0 [ \ #text(size: 9pt, g("contact").join("  ·  ")) ]
]

#if g("summary") != none and g("summary") != "" {
  section("Summary")
  g("summary")
}

#if g("experience", default: ()).len() > 0 {
  section("Experience")
  for job in g("experience") {
    v(0.35em)
    grid(
      columns: (1fr, auto),
      [*#job.at("title", default: "")* — #job.at("company", default: "")#if job.at("location", default: "") != "" [, #job.at("location")]],
      align(right, text(size: 9.5pt, job.at("dates", default: ""))),
    )
    v(-0.25em)
    for b in job.at("bullets", default: ()) [- #b]
  }
}

#if g("skills", default: ()).len() > 0 {
  section("Skills")
  for s in g("skills") [*#s.at("group", default: "")*: #s.at("items", default: ()).join(", ") \ ]
}

#if g("projects", default: ()).len() > 0 {
  section("Projects")
  for p in g("projects") [*#p.at("name", default: "")* — #p.at("description", default: "") \ ]
}

#if g("education", default: ()).len() > 0 {
  section("Education")
  for e in g("education") {
    grid(
      columns: (1fr, auto),
      [*#e.at("degree", default: "")*, #e.at("school", default: "")],
      align(right, text(size: 9.5pt, e.at("dates", default: ""))),
    )
  }
}
