-- 零售样例库：三张明细/维表 + 一张预聚合。
--
-- 本体 fixtures/ontology.v2.json 里写到的每一个物理位置，都必须在这里出现。
-- tests/test_retail.py 逐列核对：本体写了、库里没有，测试就红。
--
-- 这条断言是补出来的。补之前本体里写着 dwd_order_di.pay_amount，
-- 而整个仓库没有一张表有这一列——本体悬在半空，文章里「跑一遍就能验」没有落点。

create table dwd_order_di (
    order_id    text     not null,   -- grain
    store_id    text     not null,   -- joins_on dim_store
    dt          text     not null,   -- 下单日
    channel     text     not null,   -- 本体声明 app / miniapp / h5；数据里有脏值 'APP'
    pay_amount  real     not null,   -- gmv 的 expr 就落在这列
    is_valid    integer  not null,   -- gmv 与 order_cnt 都要求 is_valid = 1
    primary key (order_id)
);

create table dim_store (
    store_id    text     not null,   -- grain
    store_name  text,
    city        text,
    region      text,                -- 「华东那几个城市」靠它
    store_type  text,                -- 线下 / 前置仓；同店集合只含线下
    open_date   text     not null,   -- 同店第一个条件（开业满 13 个月）只能从这里推
    close_date  text,                -- null = 未闭店；同店第二个条件
    primary key (store_id)
);

create table dwd_refund_di (
    refund_id     text   not null,   -- grain
    order_id      text   not null,   -- joins_on dwd_order_di
    refund_dt     text   not null,   -- 按退款发生日归集（另一种口径见 refund_rate.do_not）
    refund_amount real   not null,
    refund_status text   not null,   -- success / partial / applying / rejected
    primary key (refund_id)
);

-- 预聚合。故意和明细对不上：它含运费、且不含前置仓。
-- 「选错表必须真的产生错数」——选错了也碰巧对，演示就没有说服力。
create table ads_store_gmv_1d (
    store_id  text  not null,
    dt        text  not null,
    gmv       real  not null,
    primary key (store_id, dt)
);
