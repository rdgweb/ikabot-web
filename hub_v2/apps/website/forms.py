from django import forms

from apps.billing import plans


class CostEstimateForm(forms.Form):
    active_subaccounts = forms.IntegerField(min_value=1, max_value=plans.ABOVE_MAX, initial=4)
    lobbies = forms.IntegerField(min_value=1, max_value=plans.ABOVE_MAX, initial=1)
    platform_agents = forms.IntegerField(min_value=0, max_value=plans.ABOVE_MAX, initial=0)
    platform_proxies = forms.IntegerField(min_value=0, max_value=plans.ABOVE_MAX, initial=0)

    def __init__(self, *args, lang='pt', **kwargs):
        super().__init__(*args, **kwargs)
        self.lang = lang
        labels = (('Subcontas ativas', 'Contas GameForge',
                   'Contas rodando na nossa plataforma', 'Contas com proxies da plataforma') if lang == 'pt' else
                  ('Active sub-accounts', 'GameForge accounts',
                   'Accounts running on our platform', 'Accounts with platform proxies'))
        for field, label in zip(self.fields.values(), labels):
            field.label = label
            field.error_messages.update(({
                'required': 'Informe uma quantidade.', 'invalid': 'Informe um número inteiro.',
                'min_value': 'Informe pelo menos %(limit_value)s.', 'max_value': 'Informe no máximo %(limit_value)s.',
            } if lang == 'pt' else {
                'required': 'Enter a count.', 'invalid': 'Enter a whole number.',
                'min_value': 'Enter at least %(limit_value)s.', 'max_value': 'Enter at most %(limit_value)s.',
            }))

    def clean(self):
        data = super().clean()
        lobbies = data.get('lobbies')
        if lobbies is not None:
            for name in ('platform_agents', 'platform_proxies'):
                if data.get(name, 0) > lobbies:
                    self.add_error(name, 'Não pode passar do número de contas.' if self.lang == 'pt' else 'It cannot exceed the number of accounts.')
        return data
