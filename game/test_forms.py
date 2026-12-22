"""The project's form templates (templates/django/forms/) render Django's widgets with daisyUI classes."""
from django import forms
from django.test import SimpleTestCase

CHOICES = [("a", "Alpha"), ("b", "Beta")]


class AllWidgetsForm(forms.Form):
    text = forms.CharField(help_text="Some help")
    number = forms.IntegerField()
    color = forms.CharField(widget=forms.ColorInput)
    date = forms.DateField(widget=forms.DateInput)
    when = forms.DateTimeField(widget=forms.DateTimeInput)
    time = forms.TimeField(widget=forms.TimeInput)
    # Any explicit type other than "text" is kept ("text" is Django's default,
    # so it cannot be told apart; use TextInput for a plain text date field).
    explicit_date = forms.DateField(widget=forms.DateInput(attrs={"type": "month"}))
    notes = forms.CharField(widget=forms.Textarea)
    choice = forms.ChoiceField(choices=CHOICES)
    many = forms.MultipleChoiceField(choices=CHOICES)
    radio = forms.ChoiceField(choices=CHOICES, widget=forms.RadioSelect)
    boxes = forms.MultipleChoiceField(choices=CHOICES, widget=forms.CheckboxSelectMultiple)
    agree = forms.BooleanField()
    upload = forms.FileField()
    split = forms.SplitDateTimeField()
    birthday = forms.DateField(widget=forms.SelectDateWidget(years=[2000, 2001]))
    custom = forms.CharField(widget=forms.TextInput(attrs={"class": "my-extra"}))
    secret = forms.CharField(widget=forms.HiddenInput)


class FormTemplateTests(SimpleTestCase):
    def setUp(self):
        self.form = AllWidgetsForm()

    def html(self, name):
        return str(self.form[name])

    def test_inputs_get_daisyui_classes(self):
        self.assertIn('class="input w-full"', self.html("text"))
        self.assertIn('class="input w-full"', self.html("number"))
        self.assertIn('class="textarea w-full"', self.html("notes"))
        self.assertIn('class="select w-full"', self.html("choice"))
        self.assertIn('class="checkbox"', self.html("agree"))
        self.assertIn('class="file-input w-full"', self.html("upload"))

    def test_class_from_python_is_kept_once(self):
        html = self.html("custom")
        self.assertIn('class="input w-full my-extra"', html)
        self.assertEqual(html.count("class="), 1)

    def test_hidden_input_gets_no_class(self):
        self.assertNotIn("class=", self.html("secret"))

    def test_color_input_is_a_small_swatch(self):
        html = self.html("color")
        self.assertIn('type="color"', html)
        self.assertNotIn("input w-full", html)

    def test_date_and_time_inputs_use_native_pickers(self):
        self.assertIn('type="date"', self.html("date"))
        self.assertIn('type="datetime-local"', self.html("when"))
        self.assertIn('type="time"', self.html("time"))
        # A type chosen in Python is respected.
        self.assertIn('type="month"', self.html("explicit_date"))

    def test_multiple_select_is_a_list_box(self):
        html = self.html("many")
        self.assertIn("multiple", html)
        self.assertIn("h-auto", html)

    def test_radio_and_checkbox_lists(self):
        radio = self.html("radio")
        self.assertEqual(radio.count('class="radio"'), 2)
        self.assertEqual(radio.count('class="label cursor-pointer gap-2 text-base-content"'), 2)
        boxes = self.html("boxes")
        self.assertEqual(boxes.count('class="checkbox"'), 2)

    def test_multi_part_widgets_sit_side_by_side(self):
        for name in ("split", "birthday"):
            html = self.html(name)
            self.assertIn('class="flex flex-wrap gap-2 sm:flex-nowrap"', html)
        self.assertEqual(self.html("birthday").count('class="select w-full"'), 3)

    def test_field_group_and_errors(self):
        form = AllWidgetsForm(data={})
        html = form["text"].as_field_group()
        self.assertIn('class="fieldset"', html)
        self.assertIn('class="fieldset-legend"', html)
        self.assertIn('id="id_text_helptext"', html)
        self.assertIn('class="errorlist text-error', html)
        self.assertIn('aria-invalid="true"', html)

    def test_other_render_styles(self):
        form = AllWidgetsForm(data={})
        self.assertIn('class="fieldset"', form.as_p())
        self.assertIn("<li><fieldset", form.as_ul())
        table = form.as_table()
        self.assertIn('<th class="align-top"><label class="fieldset-legend"', table)
        self.assertIn('class="fieldset-legend"', form["text"].label_tag())
        self.assertIn("text-error", str(form.errors))
