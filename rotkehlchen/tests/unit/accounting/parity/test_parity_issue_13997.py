"""Regression tests for independently calculated cases tracked in #13997.

Each test runs legacy accounting on an untouched database copy (before
`process_historical_balances` can split withdrawals into rewards) and runs the
history cost-basis pipeline on separate clean and incremental copies.
"""
from typing import TYPE_CHECKING

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.chain.ethereum.modules.makerdao.constants import CPT_DSR, CPT_VAULT
from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V2
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.connections.types import ConnectorIdentifier
from rotkehlchen.constants import ONE, ZERO
from rotkehlchen.constants.assets import (
    A_BCH,
    A_BSV,
    A_BTC,
    A_DAI,
    A_ETC,
    A_ETH,
    A_EUR,
    A_USD,
)
from rotkehlchen.db.connections import DBConnections
from rotkehlchen.db.upgrades.v53_v54 import _convert_margin_positions
from rotkehlchen.exchanges.data_structures import MarginPosition
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import (
    LOCATION_ARBITRUM_ONE,
    LOCATION_ETHEREUM,
    LOCATION_KRAKEN,
)
from rotkehlchen.tests.unit.accounting.parity.harness import (
    DEFAULT_EVM_ADDRESS,
    ONE_YEAR_SECS,
    SECOND_EVM_ADDRESS,
    ParityScenario,
    RuleSpec,
    evm_event,
    run_isolated_parity_scenario,
    swap_group,
    ts,
)
from rotkehlchen.types import ApiKey, CostBasisMethod, Price, Timestamp

if TYPE_CHECKING:
    from pathlib import Path

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry

A_GRT = Asset('eip155:1/erc20:0xc944E90C64B2c07662A292be6244BDf05Cda44a7')
A_GRT_ARB = Asset('eip155:42161/erc20:0x9623063377AD1B27544C965cCd7342f7EA7e88C7')

pytestmark = pytest.mark.accounting_update


def _spend_pnl_by_group(rows: list[dict[str, object]], group_id: str) -> tuple[FVal, FVal]:
    matches = [
        row for row in rows
        if row['group_identifier'] == group_id and row['event_subtype'] == 'spend'
    ]
    assert len(matches) == 1, f'Expected 1 spend row for {group_id}, got {len(matches)}'
    row = matches[0]
    taxable = FVal(str(row['realized_pnl'])) if row['realized_pnl'] is not None else ZERO
    taxfree = FVal(str(row['taxfree_pnl'])) if row['taxfree_pnl'] is not None else ZERO
    return taxable, taxfree


def test_fork_sales_eth_etc_daofork_regression(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """550 ETC post-fork sale realizes 851.625885 EUR tax-free in clean & incremental runs."""
    t1 = Timestamp(1446979735)  # 2015-11-08 (pre-fork)
    t2 = Timestamp(1461021812)  # 2016-04-18 (pre-fork)
    t3 = Timestamp(1481979135)  # 2016-12-17 (post-fork, >1yr)
    t4 = Timestamp(1482138141)  # 2016-12-19 (post-fork, >1yr)

    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=t1,
            group_id='eth-buy-prefork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_EUR, FVal('0.2315893') * FVal(1450)),
            receive=(A_ETH, FVal(1450)),
        ),
        *swap_group(
            at=t2,
            group_id='eth-sell-prefork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_ETH, FVal(50)),
            receive=(A_EUR, FVal('7.88') * FVal(50)),
            fee=(A_EUR, FVal('0.5215')),
        ),
        *swap_group(
            at=t3,
            group_id='etc-sell-postfork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_ETC, FVal(550)),
            receive=(A_EUR, FVal('1.78') * FVal(550)),
            fee=(A_EUR, FVal('0.9375')),
        ),
        *swap_group(
            at=t4,
            group_id='eth-sell-postfork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_ETH, FVal(10)),
            receive=(A_EUR, FVal('7.45') * FVal(10)),
            fee=(A_EUR, FVal('0.12')),
        ),
    ]
    scenario = ParityScenario(
        id='issue_13997_eth_etc_daofork',
        events=events,
        prices={
            (A_ETH, ts(t1)): Price(FVal('0.2315893')),
            (A_ETH, ts(t2)): Price(FVal('7.88')),
            (A_ETC, ts(t3)): Price(FVal('1.78')),
            (A_ETH, ts(t4)): Price(FVal('7.45')),
        },
        start_ts=Timestamp(1436979735),
        end_ts=Timestamp(1495751688),
        method=CostBasisMethod.FIFO,
        settings={
            'main_currency': A_EUR,
            'include_fees_in_cost_basis': False,
            'taxfree_after_period': ONE_YEAR_SECS,
        },
        use_default_rules=True,
        run_balance_pass=True,
    )
    # Split right after the pre-fork buy (2 events) + sell (3 events).
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=5,
    )
    result.assert_clean_matches_incremental()
    assert result.legacy_taxable == FVal('380.841535')
    assert result.legacy_free == FVal('923.809992')
    assert result.clean_taxable == FVal('380.841535')
    assert result.clean_free == FVal('923.809992')
    assert _spend_pnl_by_group(result.clean_cost_basis_rows, 'etc-sell-postfork') == (
        ZERO,
        FVal('851.625885'),
    )


def test_fork_sales_btc_bch_bsv_regression(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """All four BCH/BSV fork sales preserve exact FIFO inherited basis & holding period."""
    t1 = Timestamp(1491593374)  # 2017-04-07 (pre-BCH-fork)
    t2 = Timestamp(1500595200)  # 2017-07-21 (pre-BCH-fork)
    t3 = Timestamp(1512693374)  # 2017-12-08 (post-BCH, pre-BSV)
    t4 = Timestamp(1514937600)  # 2018-01-03 (post-BCH, pre-BSV)
    t5 = Timestamp(1524937600)  # 2018-04-28 (pre-BSV, >1yr from t1)
    t6 = Timestamp(1525937600)  # 2018-05-10 (pre-BSV, >1yr from t1)
    t7 = Timestamp(1552304352)  # 2019-03-11 (post-BSV, >1yr from t1)
    t8 = Timestamp(1552400000)  # 2019-03-12 (post-BSV, >1yr from t1)

    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=t1,
            group_id='btc-buy-prefork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_EUR, FVal('1128.905') * FVal('6.5')),
            receive=(A_BTC, FVal('6.5')),
            fee=(A_EUR, FVal('0.55')),
        ),
        *swap_group(
            at=t2,
            group_id='btc-sell-prefork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_BTC, FVal('0.5')),
            receive=(A_EUR, FVal('2380.835') * FVal('0.5')),
            fee=(A_EUR, FVal('0.15')),
        ),
        *swap_group(
            at=t3,
            group_id='bch-sell-post-bch-fork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_BCH, FVal('2.1')),
            receive=(A_EUR, FVal('995.935') * FVal('2.1')),
            fee=(A_EUR, FVal('0.26')),
        ),
        *swap_group(
            at=t4,
            group_id='btc-sell-post-bch-fork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_BTC, FVal('1.2')),
            receive=(A_EUR, FVal('12404.88') * FVal('1.2')),
            fee=(A_EUR, FVal('0.52')),
        ),
        *swap_group(
            at=t5,
            group_id='bch-buy-pre-bsv-fork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_EUR, FVal('1146.98')),
            receive=(A_BCH, ONE),
            fee=(A_EUR, FVal('0.52')),
        ),
        *swap_group(
            at=t6,
            group_id='bch-sell-pre-bsv-fork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_BCH, FVal('0.3')),
            receive=(A_EUR, FVal('1272.05') * FVal('0.3')),
            fee=(A_EUR, FVal('0.52')),
        ),
        *swap_group(
            at=t7,
            group_id='bch-sell-post-bsv-fork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_BCH, FVal('0.5')),
            receive=(A_EUR, FVal('114.27') * FVal('0.5')),
            fee=(A_EUR, FVal('0.52')),
        ),
        *swap_group(
            at=t8,
            group_id='bsv-sell-post-bsv-fork',
            location=LOCATION_KRAKEN,
            location_label=None,
            spend=(A_BSV, ONE),
            receive=(A_EUR, FVal('60')),
            fee=(A_EUR, FVal('0.50')),
        ),
    ]
    scenario = ParityScenario(
        id='issue_13997_btc_bch_bsv',
        events=events,
        prices={
            (A_BTC, ts(t1)): Price(FVal('1128.905')),
            (A_BTC, ts(t2)): Price(FVal('2380.835')),
            (A_BCH, ts(t3)): Price(FVal('995.935')),
            (A_BTC, ts(t4)): Price(FVal('12404.88')),
            (A_BCH, ts(t5)): Price(FVal('1146.98')),
            (A_BCH, ts(t6)): Price(FVal('1272.05')),
            (A_BCH, ts(t7)): Price(FVal('114.27')),
            (A_BSV, ts(t8)): Price(FVal('60')),
        },
        start_ts=Timestamp(1436979735),
        end_ts=Timestamp(1569693374),
        method=CostBasisMethod.FIFO,
        settings={
            'main_currency': A_EUR,
            'include_fees_in_cost_basis': False,
            'taxfree_after_period': ONE_YEAR_SECS,
        },
        use_default_rules=True,
        run_balance_pass=True,
    )
    # Split after the first 3 swaps (9 events) before later BCH/BSV trades arrive.
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=9,
    )
    result.assert_clean_matches_incremental()
    assert result.legacy_taxable == FVal('13874.358')
    assert result.legacy_free == FVal('-1533.279')
    assert result.clean_taxable == FVal('13874.358')
    assert result.clean_free == FVal('-1533.279')
    assert _spend_pnl_by_group(result.clean_cost_basis_rows, 'bch-sell-post-bch-fork') == (
        FVal('-279.237'),
        ZERO,
    )
    assert _spend_pnl_by_group(result.clean_cost_basis_rows, 'bch-sell-pre-bsv-fork') == (
        ZERO,
        FVal('42.9435'),
    )
    assert _spend_pnl_by_group(result.clean_cost_basis_rows, 'bch-sell-post-bsv-fork') == (
        ZERO,
        FVal('-507.3175'),
    )
    assert _spend_pnl_by_group(result.clean_cost_basis_rows, 'bsv-sell-post-bsv-fork') == (
        ZERO,
        FVal('-1068.905'),
    )


def test_makerdao_dsr_cross_year_withdrawal_and_sale(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """History recognizes 50 USD on Dec 31 withdrawal and 105 on Jan 1 sale.

    Untouched legacy shifts all 155 USD to year 2 with an incomplete cost basis.
    """
    t_buy = Timestamp(1701388800)       # 2023-12-01 00:00:00 UTC
    t_deposit = Timestamp(1702166400)   # 2023-12-10 00:00:00 UTC
    t_withdraw = Timestamp(1704024000)  # 2023-12-31 12:00:00 UTC
    t_sell = Timestamp(1704110400)      # 2024-01-01 12:00:00 UTC
    y2023_start = Timestamp(1672531200)  # 2023-01-01 00:00:00 UTC
    y2023_end = Timestamp(1704067199)    # 2023-12-31 23:59:59 UTC
    y2024_start = Timestamp(1704067200)  # 2024-01-01 00:00:00 UTC
    y2024_end = Timestamp(1735689599)    # 2024-12-31 23:59:59 UTC

    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=t_buy,
            group_id='buy-dai-dsr',
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            spend=(A_USD, '1000'),
            receive=(A_DAI, '1000'),
        ),
        evm_event(
            at=t_deposit,
            amount='1000',
            asset=A_DAI,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
            counterparty=CPT_DSR,
            notes='Deposit 1000 DAI into MakerDAO DSR',
        ),
        evm_event(
            at=t_withdraw,
            amount='1050',
            asset=A_DAI,
            event_type=HistoryEventType.WITHDRAWAL,
            event_subtype=HistoryEventSubType.WITHDRAW_FROM_PROTOCOL,
            counterparty=CPT_DSR,
            notes='Withdraw 1050 DAI from MakerDAO DSR',
        ),
        *swap_group(
            at=t_sell,
            group_id='sell-dai-after-dsr',
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            spend=(A_DAI, '1050'),
            receive=(A_USD, '1155'),
        ),
    ]
    scenario = ParityScenario(
        id='issue_13997_makerdao_dsr_cross_year',
        events=events,
        prices={
            (A_DAI, t_buy): Price(ONE),
            (A_DAI, t_deposit): Price(ONE),
            (A_DAI, t_withdraw): Price(ONE),
            (A_DAI, t_sell): Price(FVal('1.1')),
        },
        start_ts=y2023_start,
        end_ts=y2024_end,
        settings={'auto_create_profit_events': True},
        use_default_rules=True,
        use_real_evm_accountants=True,
        run_balance_pass=True,
    )
    # Split right after the Dec 31 withdrawal (4 events) before the Jan 1 sale.
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=4,
        query_windows={
            '2023': (y2023_start, y2023_end),
            '2024': (y2024_start, y2024_end),
        },
    )
    result.assert_clean_matches_incremental()

    assert result.clean_taxable == FVal('155')
    assert result.clean_windows['2023'] == (FVal('50'), ZERO)
    assert result.clean_windows['2024'] == (FVal('105'), ZERO)
    dai_issues = [
        kind for kind, asset in result.clean_data_issues
        if asset == A_DAI.identifier and kind in {
            IssueKind.MISSING_COST_BASIS.value,
            IssueKind.NEGATIVE_BALANCE.value,
        }
    ]
    assert dai_issues == []

    # Untouched legacy never saw the balance-pass reward split, so 2023 is 0 and 2024 is 155
    # with an incomplete cost basis (missing acquisition) for the 50 DAI gain.
    assert result.legacy_taxable == FVal('155')
    assert result.legacy_windows['2023'] == (ZERO, ZERO)
    assert result.legacy_windows['2024'] == (FVal('155'), ZERO)
    legacy_dai_sells = [
        ev for ev in result.legacy_events
        if ev.asset == A_DAI and ev.cost_basis is not None
    ]
    assert len(legacy_dai_sells) == 1
    assert legacy_dai_sells[0].cost_basis is not None
    assert legacy_dai_sells[0].cost_basis.is_complete is False


def _build_thegraph_migrated_events(original_principal: str) -> list[HistoryBaseEntry]:
    principal_usd = str(FVal(original_principal) * FVal(4))
    return [
        *swap_group(
            at=10,
            group_id='buy-grt-l1',
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            spend=(A_USD, principal_usd),
            receive=(A_GRT, original_principal),
        ),
        evm_event(
            at=20,
            amount=original_principal,
            asset=A_GRT,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            counterparty=CPT_THEGRAPH,
            notes=f'Delegate {original_principal} GRT on Ethereum',
        ),
        evm_event(
            at=30,
            amount='1000',
            asset=A_GRT,
            event_type=HistoryEventType.INFORMATIONAL,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            counterparty=CPT_THEGRAPH,
            extra_data={'delegator_l2': SECOND_EVM_ADDRESS},
            notes='Migrate 1000 GRT delegation to Arbitrum',
        ),
        *swap_group(
            at=40,
            group_id='buy-grt-l2',
            location=LOCATION_ARBITRUM_ONE,
            location_label=SECOND_EVM_ADDRESS,
            spend=(A_USD, '40'),
            receive=(A_GRT_ARB, '10'),
        ),
        evm_event(
            at=50,
            amount='10',
            asset=A_GRT_ARB,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            location=LOCATION_ARBITRUM_ONE,
            location_label=SECOND_EVM_ADDRESS,
            counterparty=CPT_THEGRAPH,
            notes='Delegate 10 GRT on Arbitrum',
        ),
        evm_event(
            at=60,
            amount='1015',
            asset=A_GRT_ARB,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REMOVE_ASSET,
            location=LOCATION_ARBITRUM_ONE,
            location_label=SECOND_EVM_ADDRESS,
            counterparty=CPT_THEGRAPH,
            notes='Withdraw 1015 GRT on Arbitrum',
        ),
    ]


@pytest.mark.parametrize('auto_create_profit_events', [False, True])
@pytest.mark.parametrize(
    ('original_principal', 'expected_history_taxable'),
    [
        ('1000', FVal('20')),
        ('900', FVal('420')),
    ],
    ids=['principal_1000', 'principal_900'],
)
def test_thegraph_migrated_delegation_across_delegators(
        database: DBHandler,
        tmp_path: Path,
        auto_create_profit_events: bool,
        original_principal: str,
        expected_history_taxable: FVal,
) -> None:
    """History tracks migrated principal across delegators; legacy over-reports 4,020 USD."""
    scenario = ParityScenario(
        id=f'issue_13997_thegraph_migrated[{original_principal},auto={auto_create_profit_events}]',
        events=_build_thegraph_migrated_events(original_principal),
        default_prices={A_GRT: Price(FVal(4)), A_GRT_ARB: Price(FVal(4))},
        settings={'auto_create_profit_events': auto_create_profit_events},
        use_default_rules=True,
        use_real_evm_accountants=True,
        run_balance_pass=True,
    )
    # Split right after the L1->L2 migration (4 events) before L2 deposit and withdrawal.
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=4,
    )
    result.assert_clean_matches_incremental()
    assert result.clean_taxable == expected_history_taxable
    assert result.clean_free == ZERO
    grt_issues = [
        kind for kind, asset in result.clean_data_issues
        if asset in {A_GRT.identifier, A_GRT_ARB.identifier} and kind in {
            IssueKind.MISSING_COST_BASIS.value,
            IssueKind.NEGATIVE_BALANCE.value,
        }
    ]
    assert grt_issues == []
    # Legacy callback tracks principal by address and misses migration income.
    assert result.legacy_taxable == FVal('4020')
    assert result.legacy_free == ZERO


def _build_thegraph_ordinary_events() -> list[HistoryBaseEntry]:
    return [
        *swap_group(
            at=10,
            group_id='buy-grt-ordinary',
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            spend=(A_USD, '1000'),
            receive=(A_GRT, '1000'),
        ),
        evm_event(
            at=20,
            amount='995',
            asset=A_GRT,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            counterparty=CPT_THEGRAPH,
            notes='Delegate 995 GRT to indexer',
        ),
        evm_event(
            at=30,
            amount='1005',
            asset=A_GRT,
            event_type=HistoryEventType.STAKING,
            event_subtype=HistoryEventSubType.REMOVE_ASSET,
            location=LOCATION_ETHEREUM,
            location_label=DEFAULT_EVM_ADDRESS,
            counterparty=CPT_THEGRAPH,
            notes='Withdraw 1005 GRT from indexer',
        ),
    ]


@pytest.mark.parametrize('auto_create_profit_events', [False, True])
def test_thegraph_ordinary_reward_control(
        database: DBHandler,
        tmp_path: Path,
        auto_create_profit_events: bool,
) -> None:
    """Control (#13984): ordinary 10 USD Graph reward matches legacy and history."""
    scenario = ParityScenario(
        id=f'issue_13997_thegraph_ordinary_control[auto={auto_create_profit_events}]',
        events=_build_thegraph_ordinary_events(),
        default_prices={A_GRT: Price(ONE)},
        settings={'auto_create_profit_events': auto_create_profit_events},
        use_default_rules=True,
        use_real_evm_accountants=True,
        run_balance_pass=True,
    )
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=3,
    )
    result.assert_clean_matches_incremental()
    assert result.clean_taxable == FVal('10')
    assert result.clean_free == ZERO
    assert result.legacy_taxable == FVal('10')
    assert result.legacy_free == ZERO


@pytest.mark.parametrize('auto_create_profit_events', [False, True])
@pytest.mark.parametrize(
    ('variant', 'expected_legacy_taxable'),
    [
        ('ordinary', FVal('10')),
        ('migrated', FVal('4020')),
    ],
)
def test_thegraph_reward_rule_override_non_taxable(
        database: DBHandler,
        tmp_path: Path,
        auto_create_profit_events: bool,
        variant: str,
        expected_legacy_taxable: FVal,
) -> None:
    """Non-taxable The Graph reward rule is respected by history and ignored by legacy."""
    if variant == 'ordinary':
        events = _build_thegraph_ordinary_events()
        default_prices = {A_GRT: Price(ONE)}
        split_index = 3
    else:
        events = _build_thegraph_migrated_events('1000')
        default_prices = {A_GRT: Price(FVal(4)), A_GRT_ARB: Price(FVal(4))}
        split_index = 4

    scenario = ParityScenario(
        id=f'issue_13997_thegraph_override[{variant},auto={auto_create_profit_events}]',
        events=events,
        default_prices=default_prices,
        settings={'auto_create_profit_events': auto_create_profit_events},
        use_default_rules=True,
        rules=[
            RuleSpec(
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.REWARD,
                counterparty=CPT_THEGRAPH,
                taxable=False,
            ),
        ],
        use_real_evm_accountants=True,
        run_balance_pass=True,
    )
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=split_index,
    )
    result.assert_clean_matches_incremental()
    assert result.clean_taxable == ZERO
    assert result.clean_free == ZERO
    assert result.legacy_taxable == expected_legacy_taxable
    assert result.legacy_free == ZERO


def test_borrowing_expense_controls(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Control (#13981): Aave V2 (-15 USD) and MakerDAO vault (-25 USD) borrow expenses match."""
    aave_scenario = ParityScenario(
        id='issue_13997_aave_v2_borrow_expense',
        events=[
            *swap_group(
                at=10,
                group_id='buy-dai-aave-interest',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_USD, '15'),
                receive=(A_DAI, '15'),
            ),
            evm_event(
                at=20,
                amount='100',
                asset=A_DAI,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                counterparty=CPT_AAVE_V2,
                notes='Borrow 100 DAI from AAVE v2',
            ),
            evm_event(
                at=30,
                amount='115',
                asset=A_DAI,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.PAYBACK_DEBT,
                counterparty=CPT_AAVE_V2,
                notes='Repay 115 DAI on AAVE v2',
            ),
        ],
        default_prices={A_DAI: Price(ONE)},
        use_default_rules=True,
        use_real_evm_accountants=True,
        run_balance_pass=True,
    )
    aave_result = run_isolated_parity_scenario(
        database,
        aave_scenario,
        tmp_path / 'aave',
        incremental_split_index=3,
    )
    aave_result.assert_clean_matches_incremental()
    assert aave_result.clean_taxable == FVal('-15')
    assert aave_result.legacy_taxable == FVal('-15')

    vault_scenario = ParityScenario(
        id='issue_13997_makerdao_vault_borrow_expense',
        events=[
            *swap_group(
                at=10,
                group_id='buy-dai-vault-fee',
                location=LOCATION_ETHEREUM,
                location_label=DEFAULT_EVM_ADDRESS,
                spend=(A_USD, '25'),
                receive=(A_DAI, '25'),
            ),
            evm_event(
                at=20,
                amount='500',
                asset=A_DAI,
                event_type=HistoryEventType.WITHDRAWAL,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                counterparty=CPT_VAULT,
                extra_data={'cdp_id': '1'},
                notes='Generate 500 DAI from MakerDAO Vault 1',
            ),
            evm_event(
                at=30,
                amount='525',
                asset=A_DAI,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.PAYBACK_DEBT,
                counterparty=CPT_VAULT,
                extra_data={'cdp_id': '1'},
                notes='Payback 525 DAI to MakerDAO Vault 1',
            ),
        ],
        default_prices={A_DAI: Price(ONE)},
        use_default_rules=True,
        use_real_evm_accountants=True,
        run_balance_pass=True,
    )
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM history_events')
    vault_result = run_isolated_parity_scenario(
        database,
        vault_scenario,
        tmp_path / 'vault',
        incremental_split_index=3,
    )
    vault_result.assert_clean_matches_incremental()
    assert vault_result.clean_taxable == FVal('-25')
    assert vault_result.legacy_taxable == FVal('-25')


def test_kraken_margin_control(
        database: DBHandler,
        tmp_path: Path,
) -> None:
    """Control (#13982): Kraken margin settlements, fees, and spot sale equal 1,172 USD."""
    events: list[HistoryBaseEntry] = [
        *swap_group(
            at=100,
            group_id='kraken-spot-buy',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_USD, '2000'),
            receive=(A_ETH, '1'),
        ),
        *swap_group(
            at=400,
            group_id='kraken-spot-sell',
            location=LOCATION_KRAKEN,
            location_label='kraken',
            spend=(A_ETH, '1'),
            receive=(A_USD, '2500'),
        ),
    ]
    margin_positions = [
        MarginPosition(
            location=LOCATION_KRAKEN,
            open_time=ts(150),
            close_time=ts(200),
            profit_loss=FVal('0.5'),
            pl_currency=A_ETH,
            fee=FVal('0.01'),
            fee_currency=A_ETH,
            link='margin-profit-1',
            notes='Winning ETH margin position',
        ),
        MarginPosition(
            location=LOCATION_KRAKEN,
            open_time=ts(250),
            close_time=ts(300),
            profit_loss=FVal('-0.2'),
            pl_currency=A_ETH,
            fee=FVal('0.01'),
            fee_currency=A_ETH,
            link='margin-loss-2',
            notes='Losing ETH margin position',
        ),
    ]
    with database.user_write() as cursor:
        DBConnections.add(
            write_cursor=cursor,
            name='kraken',
            connector=ConnectorIdentifier(LOCATION_KRAKEN),
            location=LOCATION_KRAKEN,
            api_key=ApiKey('test'),
            api_secret=None,
        )
        database.add_margin_positions(cursor, margin_positions)
        _convert_margin_positions(database, cursor)

    scenario = ParityScenario(
        id='issue_13997_kraken_margin_control',
        events=events,
        prices={
            (A_ETH, ts(100)): Price(FVal('2000')),
            (A_ETH, ts(200)): Price(FVal('2400')),
            (A_ETH, ts(300)): Price(FVal('2600')),
            (A_ETH, ts(400)): Price(FVal('2500')),
        },
        use_default_rules=True,
        run_balance_pass=True,
    )
    # Split after spot buy (2 events) + margin events, before spot sell arrives.
    result = run_isolated_parity_scenario(
        database,
        scenario,
        tmp_path,
        incremental_split_index=2,
    )
    result.assert_clean_matches_incremental()
    assert result.clean_taxable == FVal('1172')
    assert result.clean_free == ZERO
    assert result.legacy_taxable == FVal('1172')
    assert result.legacy_free == ZERO
