from dataclasses import dataclass, field


@dataclass
class JobListing:
    """Représente une offre d'emploi extraite de Cadremploi."""

    id: str
    title: str
    company: str
    location: str
    posted_at: str
    contract_type: str
    salary: str
    experience: str
    description_snippet: str
    url: str

    def to_dict(self) -> dict:
        """Convertit l'offre en dictionnaire."""
        return {
            "id": self.id,
            "title": self.title,
            "company": self.company,
            "location": self.location,
            "posted_at": self.posted_at,
            "contract_type": self.contract_type,
            "salary": self.salary,
            "experience": self.experience,
            "description_snippet": self.description_snippet,
            "url": self.url,
        }

    def to_markdown(self) -> str:
        """Formate l'offre en Markdown lisible avec emojis."""
        lines = [
            f"### {self.title}",
            f"🏢 **Entreprise** : {self.company}",
            f"📍 **Lieu** : {self.location}",
            f"📄 **Contrat** : {self.contract_type}",
            f"💰 **Salaire** : {self.salary}",
            f"🎓 **Expérience** : {self.experience}",
            f"🕐 **Publié** : {self.posted_at}",
        ]
        if self.description_snippet:
            lines.append(f"📝 **Aperçu** : {self.description_snippet}")
        lines.append(f"🔗 **Lien** : {self.url}")
        return "\n".join(lines)
