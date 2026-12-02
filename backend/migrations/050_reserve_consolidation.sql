-- 050: 跨批三色备线合算（领线单）、完工回执与不可变合算快照
-- 胸袋批领线后仍可能返工：在固定备用下限之外，按开单拟合独立预测“再绣一只”
-- 的三色用量，按三色独立、联合够用概率 >= 95% 配置最轻的一组概率备用。

-- 批状态增加 completed：收到完工回执后才把该批移出合算集合
ALTER TABLE lining_cards DROP CONSTRAINT IF EXISTS lining_cards_state_check;
ALTER TABLE lining_cards
    ADD CONSTRAINT lining_cards_state_check
    CHECK (state IN ('queued', 'estimated', 'unsupported', 'issued', 'completed'));

CREATE SEQUENCE IF NOT EXISTS reserve_plan_code_seq START 1;

-- 合算单（领线单）：每次合算成功生成一行不可变快照，旧单保留可对账
CREATE TABLE reserve_consolidations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL UNIQUE,
    trigger text NOT NULL CHECK (trigger IN ('recompute', 'issue', 'completion', 'startup')),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded')),
    target_probability double precision NOT NULL CHECK (target_probability BETWEEN 0.5 AND 1),
    joint_probability double precision NOT NULL CHECK (joint_probability BETWEEN 0 AND 1),
    method text NOT NULL,
    model_digest text,
    feasible boolean NOT NULL,
    shortages jsonb NOT NULL DEFAULT '[]'::jsonb,
    stock_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb,
    batch_snapshot jsonb NOT NULL DEFAULT '[]'::jsonb,
    color_snapshot jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_by bigint REFERENCES users,
    created_at timestamptz NOT NULL DEFAULT now(),
    superseded_at timestamptz
);

CREATE INDEX reserve_consolidations_active_idx
    ON reserve_consolidations (id DESC) WHERE status = 'active';

-- 每张合算单的各色预留克数（固定备用 + 概率备用）
CREATE TABLE reserve_plan_colors (
    plan_id bigint NOT NULL REFERENCES reserve_consolidations(id) ON DELETE CASCADE,
    color text NOT NULL REFERENCES thread_bins,
    stock_grams integer NOT NULL CHECK (stock_grams >= 0),
    fixed_floor integer NOT NULL CHECK (fixed_floor >= 0),
    demand_mean_grams double precision NOT NULL,
    demand_std_grams double precision NOT NULL CHECK (demand_std_grams >= 0),
    marginal_probability double precision NOT NULL CHECK (marginal_probability BETWEEN 0 AND 1),
    safety_grams integer NOT NULL CHECK (safety_grams >= 0),
    reserved_grams integer NOT NULL CHECK (reserved_grams >= 0),
    shortfall_grams integer NOT NULL CHECK (shortfall_grams >= 0),
    PRIMARY KEY (plan_id, color)
);

-- 每张合算单当时纳入的批次及其“再绣一只”三色独立预测。
-- 注意：card_id 不设外键——合算快照会包含所有在算批次，发袋/回执并发事务各自
-- 持有本批 lining_cards 的 FOR UPDATE 行锁，子表外键的 FOR KEY SHARE 会与
-- 他事务的行锁、合算咨询锁构成死锁环；快照本身已在 batch_snapshot jsonb 中
-- 完整留存批次信息，批次也不会被删除。
CREATE TABLE reserve_plan_batches (
    plan_id bigint NOT NULL REFERENCES reserve_consolidations(id) ON DELETE CASCADE,
    card_id bigint NOT NULL,
    batch_code text NOT NULL,
    motif_code text NOT NULL,
    phase text NOT NULL CHECK (phase IN ('embroidering', 'new')),
    pockets integer NOT NULL CHECK (pockets BETWEEN 1 AND 30),
    model_digest text,
    per_piece_mean jsonb NOT NULL,
    per_piece_std jsonb NOT NULL,
    standalone_safety jsonb NOT NULL,
    PRIMARY KEY (plan_id, card_id)
);
CREATE INDEX reserve_plan_batches_card_idx ON reserve_plan_batches (card_id);

-- 完工回执：receipt_code 为幂等键；同一回执重试只回放首次结果，不重复释放
CREATE TABLE completion_receipts (
    receipt_code text PRIMARY KEY,
    card_id bigint NOT NULL REFERENCES lining_cards,
    actor bigint NOT NULL REFERENCES users,
    note text,
    status text NOT NULL DEFAULT 'received' CHECK (status IN ('received', 'applied', 'failed')),
    error text,
    plan_code text REFERENCES reserve_consolidations(code),
    released jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    applied_at timestamptz
);

-- 一个批至多有一张成功应用的完工回执
CREATE UNIQUE INDEX completion_receipts_applied_card_uidx
    ON completion_receipts (card_id) WHERE status = 'applied';
