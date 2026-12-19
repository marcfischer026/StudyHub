"""Which sources of a subject may travel in a course package (R1), the course it belongs to, and
whether the lecturer agreed. Every source starts private."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..services import course_package

LABELS = {"private": "Private (stays here)", "course_only": "Course only", "allowed": "Allowed"}
WARNING = (
    "Slides are protected by copyright. Passing on recordings or transcripts of words not spoken in public without "
    "consent can be a criminal offence in Germany (§ 201 StGB). Ask the lecturer first; without their consent no "
    "transcript goes into a package. Derived content (objectives, questions, exam signals) always goes; your answers, "
    "notes, scans and profile never do."
)


class SharingDialog(QDialog):
    def __init__(self, subject, view, parent=None):
        super().__init__(parent)
        self.subject = subject
        self.setWindowTitle(f"Sharing of Sources · {view.name}")
        self.resize(720, 520)
        info = course_package.sharing(subject)
        layout = QVBoxLayout(self)
        warning = QLabel(WARNING, wordWrap=True)
        layout.addWidget(warning)

        form = QFormLayout()
        course = info["course"]
        self.fields = {}
        for key, label in (("institution", "University"), ("course", "Course"), ("semester", "Semester")):
            edit = QLineEdit(course.get(key, ""))
            form.addRow(label, edit)
            self.fields[key] = edit
        consent = info["consent"]
        self.consent = QCheckBox("The lecturer agreed that transcripts and slide text may be shared in this course")
        self.consent.setChecked(bool(consent.get("given")))
        self.consent_by = QLineEdit(consent.get("by", ""), placeholderText="Who agreed, and how (e.g. by e-mail on 12 Jan)")
        form.addRow("", self.consent)
        form.addRow("Consent", self.consent_by)
        layout.addLayout(form)

        self.sources = course_package.sources(view)
        table = QTableWidget(len(self.sources), 3)
        table.setHorizontalHeaderLabels(["Source", "Kind", "Share"])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.combos = []
        for row, source in enumerate(self.sources):
            table.setItem(row, 0, QTableWidgetItem(f"{source['ref']} · {source['name']}"))
            table.setItem(row, 1, QTableWidgetItem("Slides / document" if source["kind"] == "document" else "Transcript"))
            combo = QComboBox()
            for key, label in LABELS.items():
                combo.addItem(label, key)
            combo.setCurrentIndex(list(LABELS).index(source["share"]))
            table.setCellWidget(row, 2, combo)
            self.combos.append(combo)
        layout.addWidget(table)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self) -> None:
        course_package.set_course(self.subject, **{k: e.text() for k, e in self.fields.items()})
        before = course_package.sharing(self.subject)["consent"]
        if self.consent.isChecked() != bool(before.get("given")) or self.consent_by.text().strip() != before.get("by", ""):
            course_package.set_consent(self.subject, self.consent.isChecked(), by=self.consent_by.text())
        for source, combo in zip(self.sources, self.combos):
            if combo.currentData() != source["share"]:
                course_package.set_share(self.subject, source["key"], combo.currentData())
        self.accept()
