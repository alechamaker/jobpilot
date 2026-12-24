// Cover letter template; data comes in through sys.inputs.data as JSON.
#let d = json(bytes(sys.inputs.data))
#let paper = sys.inputs.at("paper", default: "us-letter")

#set document(title: "Cover letter")
#set page(paper: paper, margin: (x: 1in, y: 0.9in))
#set text(font: ("Libertinus Serif", "New Computer Modern"), size: 11pt, lang: "en")
#set par(justify: false, leading: 0.65em, spacing: 1.1em)

#text(size: 15pt, weight: "bold", d.at("name", default: ""))
#if d.at("contact", default: ()).len() > 0 [ \ #text(size: 9.5pt, d.at("contact").join("  ·  ")) ]

#v(1.2em)
#d.at("date", default: "")

#v(0.6em)
#d.at("greeting", default: "Dear Hiring Team,")

#for p in d.at("paragraphs", default: ()) [
  #p

]

Sincerely, \
#d.at("name", default: "")
