"""Native, independently exclusive radio choices for structured ratings."""
import qt


class RadioChoices:
    def __init__(self, parent, options, changed):
        self.group = qt.QButtonGroup(parent)
        self.group.setExclusive(True)
        self.buttons = {}
        for value, label in options:
            button = qt.QRadioButton(label, parent)
            self.group.addButton(button)
            button.connect("toggled(bool)", lambda checked: changed() if checked else None)
            self.buttons[value] = button
        self.set_value(None)

    @property
    def value(self):
        return next((value for value, button in self.buttons.items() if button.isChecked()), None)

    def set_value(self, value):
        if value in self.buttons:
            self.buttons[value].setChecked(True)
        else:
            self.group.setExclusive(False)
            for button in self.buttons.values():
                button.setChecked(False)
            self.group.setExclusive(True)
