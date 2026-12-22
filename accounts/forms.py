from django import forms


class InviteForm(forms.Form):
    note = forms.CharField(
        max_length=200, required=False,
        help_text="Who or where the link is for, e.g. “#general on Discord”.",
    )
    max_uses = forms.IntegerField(
        min_value=1, max_value=200, initial=1, label="Number of accounts",
        help_text="How many people can sign up with this link.",
    )
    valid_days = forms.IntegerField(min_value=1, max_value=90, initial=7, label="Valid for (days)")
