# 委托加工跨厂锁价与指数月结

资料对应一份跨厂加工合同的价格权、投料实绩、指数及账期交换。所有组织、资料、金额和业务回执均为合成。

完整数据口径见[《委托加工与指数结算格式》](交换记录.md)。输入使用 UTF-8 JSON，资料原件均为 UTF-8 文本。

环境使用 CPython 3.11 标准库，无需安装第三方依赖。

```sh
python3 -m unittest discover -s tests -v
```

## 交易服务

`settlement/` 是记录锁价权、投料实绩与指数月结的交易服务，只依赖标准库。

```python
from settlement import SettlementService

service = SettlementService.from_directory("inputs")
service.lockable("X1")                 # 销售开单前：该厂点还能锁多少
service.floor_outstanding("2026-11")   # 谁仍欠多少保底（随厂点或随法人）
service.price_work("PB21")             # 一条实绩按实际加工日期/厂点取指数
service.pending()                      # 还在等其他凭据的实绩与可往下办的账期
service.sealed_view("A202611-X")        # 已封账那一版
service.variance("A202611-X")           # 与今天掌握情况的差额及成因
```

只读报表：

```sh
python3 -m settlement.cli inputs --as-of 2026-11-30T00:00:00+08:00
python3 -m settlement.cli inputs --closing A202611-X
```

主要口径：

- 余额：价格权总量减去已转出、已加工和仍被确认保留的部分；同一余额的两个确认不能同时超额占用。
- 转让：只能转未开工的量，受让厂点在同一合同内取得该价格权的使用权；保底是否随之转移由 `floor_owner` 决定。
- 退单与停机：只释放通知时点尚未加工的量，已加工部分不受影响。
- 指数：按实际加工日期所在账期和厂点所在地区取值，与报送时间无关；原值仅有暂值时按合同暂计并继续等正式值，缺失时按 `fallback` 决定是否采用替代地区及是否仍等原指数，无依据则金额待定。
- 月结：只有财务双方确认的区间才成为对账承诺；封账版落定当时的金额，之后的指数更正、跨期追加实绩和保底减少只形成与原账对应的差额。
