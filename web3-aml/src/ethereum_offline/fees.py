"""按外层哈希取一次费用，费用不参与本金余额及归因。"""

from decimal import Decimal, localcontext

from .config import ADDRESS, JobError


def uint(value, name):
    if not value or not value.isascii() or not value.isdecimal():
        raise JobError(f"{name} 必须是非负十进制整数")
    return str(int(value))


def fee_record(tx, payer, gas_price, gas_used):
    if not ADDRESS.fullmatch(payer):
        raise JobError(f"手续费实际付费地址无效：{tx}")
    price, used = uint(gas_price, "gas_price"), uint(gas_used, "gas_used")
    # 先用整数乘法获得精确 Wei，独立于归因的 Decimal 精度设置。
    wei = int(price) * int(used)
    with localcontext() as ctx:
        ctx.prec = max(80, len(str(wei)) + 18)
        eth = format(Decimal(wei).scaleb(-18), "f")
    return dict(tx_hash=tx, payer=payer, gas_price=price, gas_used=used, fee_wei=str(wei), fee_eth=eth)
