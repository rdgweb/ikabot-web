"""Product units and disclosures shared by the public pricing and sign-up pages."""
from apps.billing import plans
from apps.billing.quotas import trial_lobbies
from apps.proxy.platform import PROXIES_PER_ACCOUNT


def offer_content(lang):
    agent, proxy = plans.brl(plans.ADDON_AGENT), plans.brl(plans.ADDON_PROXIES)
    if lang == 'en':
        return {
            'title': 'Plan + optional services: see the whole monthly cost',
            'intro': 'The plan covers active sub-accounts. The platform agent and proxies are separate services.',
            'agent': f'{agent}/month, up to {plans.ACCOUNTS_PER_AGENT} GameForge accounts', 'proxy': f'{proxy} per GameForge account/month ({PROXIES_PER_ACCOUNT} reserved proxies)',
            'own': 'Your own agent and proxies have no IkaHub add-on fee. You provide the machine and proxies and pay any external provider costs.',
            'closed': 'Subscriptions are not open. These are reference prices, not an active payment request. Beta access follows your invitation and any trial or courtesy granted.',
            'open': 'Monthly subscription. A trial or courtesy can cover services temporarily; review the dates in your organization before paying.',
            'trial': f'7 days free, up to 4 sub-accounts, without a card. On our platform, up to {trial_lobbies()} GameForge account(s), subject to capacity. Nothing is charged when it ends.',
            'simulate': 'Estimate your monthly cost', 'calculate': 'Calculate estimate', 'base': 'Plan',
            'updating': 'Updating estimate…', 'update_error': 'The estimate could not be updated. Check your connection and change a quantity to try again.',
            'agents': 'On our platform', 'proxies': 'Platform proxies', 'total': 'Total',
            'per_month': '/month', 'up_to': 'up to', 'characters': 'sub-accounts',
            'estimate_note': 'The first payment is this same total. What you switch on later charges the remaining days.',
            'pricing_link': 'See prices and estimate your total before choosing',
        }
    return {
        'title': 'Plano + serviços opcionais: veja o custo mensal completo',
        'intro': 'O plano cobre subcontas ativas. O agente e os proxies da plataforma são serviços separados.',
        'agent': f'{agent}/mês, até {plans.ACCOUNTS_PER_AGENT} contas GameForge', 'proxy': f'{proxy} por conta GameForge/mês ({PROXIES_PER_ACCOUNT} proxies reservados)',
        'own': 'Agente e proxies próprios não geram adicional no IkaHub. Você fornece a máquina e os proxies e arca com eventuais custos dos seus provedores.',
        'closed': 'As assinaturas ainda não estão abertas. Estes são preços de referência, não um pedido de pagamento. O acesso no beta segue o convite e o teste ou cortesia liberados.',
        'open': 'Assinatura mensal. Teste ou cortesia podem cobrir serviços temporariamente; confira os prazos na sua organização antes de pagar.',
        'trial': f'7 dias grátis, até 4 subcontas, sem cartão. Na nossa plataforma, até {trial_lobbies()} conta(s) GameForge, conforme as vagas. Nada é cobrado quando ele termina.',
        'simulate': 'Simule seu custo mensal', 'calculate': 'Calcular estimativa', 'base': 'Plano',
        'updating': 'Atualizando estimativa…', 'update_error': 'Não foi possível atualizar a estimativa. Confira sua conexão e altere uma quantidade para tentar novamente.',
        'agents': 'Na nossa plataforma', 'proxies': 'Proxies da plataforma', 'total': 'Total',
        'per_month': '/mês', 'up_to': 'até', 'characters': 'subcontas',
        'estimate_note': 'A primeira cobrança é este mesmo total. O que for ligado depois cobra os dias que faltam.',
        'pricing_link': 'Veja os preços e simule o total antes de escolher',
    }
