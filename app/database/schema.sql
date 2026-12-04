PRAGMA foreign_keys = ON;

-- 1. 群组核心配置表
CREATE TABLE IF NOT EXISTS group_settings (
    group_id INTEGER PRIMARY KEY,
    group_title TEXT NOT NULL,
    is_active BOOLEAN DEFAULT TRUE,
    added_by_user_id BIGINT,
    added_by_username TEXT,
    store_chat_data BOOLEAN DEFAULT FALSE,
    invite_link TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 1b. 全局配置表（v4.8）：key/value 键值对，如全局 Ollama 隧道地址 ollama_base_url。
CREATE TABLE IF NOT EXISTS global_settings (
    key TEXT PRIMARY KEY,
    value TEXT DEFAULT '',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 1c. 本地模型白名单（v4.8，pao 2026-11-29 02:13 定）：只有这里的群能用
-- 本地聊天模型；种子为拥抱A i / FoxAI / Ant.AI，表非空后绝不覆盖 pao 的增删。
CREATE TABLE IF NOT EXISTS llm_allowed_groups (
    group_id INTEGER PRIMARY KEY,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. 独立消息模板库表 (解耦复用)
CREATE TABLE IF NOT EXISTS message_templates (
    template_id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER,                        -- 允许为 NULL (系统全局模板) 或指定群专属
    owner_user_id INTEGER,                   -- 创建者 Telegram user_id (NULL=系统全局或旧模板)
    template_name TEXT NOT NULL,             -- 模板名称 (例如: 新手日常欢迎语)
    media_type TEXT DEFAULT 'none',          -- 'none', 'photo', 'animation'
    media_source TEXT,                       -- 图片外链 URL 或 TG file_id
    content TEXT NOT NULL,                   -- 消息正文 (支持 HTML 与插值占位符)
    buttons_json TEXT DEFAULT '[]',          -- 按钮矩阵 JSON: [[{"text":"官网","url":"https://..."}]]
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 2b. 全局配置档案表 (v5.5：管理员把某群配置存成一份全局配置，只归保存者本人；
--    profile_id 用 Python 生成的 hex 文本主键，两端数据库都不用序列)
CREATE TABLE IF NOT EXISTS global_config_profiles (
    profile_id TEXT PRIMARY KEY,
    owner_user_id INTEGER NOT NULL,
    profile_name TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(owner_user_id, profile_name)
);

-- 2c. 我的收藏表 (v5.15：面板功能卡片的星星收藏，按 Telegram 账号存，换设备还在；
--    module_id 是 HUB_MODULES 的 id，全 30 个功能都能收藏)
CREATE TABLE IF NOT EXISTS user_favorites (
    user_id INTEGER NOT NULL,
    module_id TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, module_id)
);

-- 3. 入群验证配置表
CREATE TABLE IF NOT EXISTS group_captcha_settings (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT TRUE,
    captcha_type TEXT DEFAULT 'math',        -- 'click' (单选), 'math' (四则算术), 'choice' (图符匹配)
    timeout INTEGER DEFAULT 60,              -- 超时秒数 (默认 60s)
    action_on_fail TEXT DEFAULT 'kick',      -- 'kick' (踢出可再进) 或 'ban' (拉黑) 或 'mute_permanent' (永久禁言、不移除)
    auto_delete_prompt BOOLEAN DEFAULT TRUE, -- 完成/超时后是否自动删除验证题
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 4. 待完成验证任务跟踪表 (内存与恢复使用)
CREATE TABLE IF NOT EXISTS pending_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    expected_answer TEXT NOT NULL,
    expire_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(group_id, user_id)
);

-- 4b. 验证黑名单：验证超时被永久禁言的用户（只记 captcha_timeout），面板可一键解除禁言
CREATE TABLE IF NOT EXISTS group_blacklist (
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    user_name TEXT DEFAULT '',
    reason TEXT DEFAULT 'captcha_timeout',  -- 'captcha_timeout' (超时未通过验证)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (group_id, user_id),
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 5. 入群欢迎配置表 (关联消息模板)
CREATE TABLE IF NOT EXISTS group_welcome_settings (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT TRUE,
    active_template_id INTEGER,              -- 当前生效的消息模板 ID
    delete_ttl INTEGER DEFAULT 120,          -- 自动撤回秒数 (0=不撤回, 默认 120 秒)
    clean_previous BOOLEAN DEFAULT TRUE,     -- 进新人时是否自动撤回上一条未销毁欢迎语
    last_welcome_message_id INTEGER DEFAULT NULL,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE,
    FOREIGN KEY(active_template_id) REFERENCES message_templates(template_id) ON DELETE SET NULL
);

-- 6. 敏感词规则表
CREATE TABLE IF NOT EXISTS group_sensitive_rules (
    rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    pattern TEXT NOT NULL,                   -- 敏感词或正则表达式
    match_type TEXT DEFAULT 'contains',      -- 'contains', 'exact', 'regex'
    punish_action TEXT DEFAULT 'delete_only',-- 'delete_only', 'mute', 'mute_permanent', 'kick', 'ban'
    mute_duration INTEGER DEFAULT 3600,      -- 禁言时长(秒)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 7. 广告与外链安全策略表
CREATE TABLE IF NOT EXISTS group_moderation_settings (
    group_id INTEGER PRIMARY KEY,
    block_tg_links BOOLEAN DEFAULT TRUE,     -- 拦截 t.me 链接
    block_all_urls BOOLEAN DEFAULT FALSE,    -- 拦截一切外部链接
    block_forwards BOOLEAN DEFAULT FALSE,    -- 拦截频道/他人转发消息
    send_warning_msg BOOLEAN DEFAULT TRUE,   -- 是否发送违规告警
    warning_ttl INTEGER DEFAULT 5,           -- 警告消息自动销毁秒数 (默认 5 秒)
    max_warn_count INTEGER DEFAULT 3,        -- 累计违规封禁阈值
    warn_action TEXT DEFAULT 'kick',         -- 达到阈值处罚: 'kick', 'ban', 'mute', 'mute_permanent'
    moderate_admins INTEGER DEFAULT 0,       -- 连管理员也拦截 (测试用, 默认关: 管理员豁免)
    delete_external_mentions INTEGER DEFAULT 0, -- v4.6: 自动删除 @群外用户的消息 (默认关)
    admin_mention_mute INTEGER DEFAULT 1, -- v5.0: 管理员 @某人 + "禁言 N 小时" 直接禁言 (默认开)
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 8. 用户违规累计表
CREATE TABLE IF NOT EXISTS user_warn_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    warn_count INTEGER DEFAULT 1,
    last_violation_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(group_id, user_id),
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 8b. 今日运势配置表（每群开关 + 档位 JSON：[{name, weight, lines}]）
CREATE TABLE IF NOT EXISTS group_fortune_settings (
    group_id INTEGER PRIMARY KEY,
    enabled INTEGER DEFAULT 1,
    tiers_json TEXT,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 8c. 用户每日运势（全局一天一种：同一 user 同一天只有一条，不分群）
CREATE TABLE IF NOT EXISTS user_daily_fortune (
    user_id INTEGER NOT NULL,
    fortune_date TEXT NOT NULL,
    tier_name TEXT NOT NULL,
    line_text TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(user_id, fortune_date)
);

-- 9. 本地 Ollama AI 配置表
CREATE TABLE IF NOT EXISTS group_llm_settings (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT FALSE,
    base_url TEXT DEFAULT 'http://host.docker.internal:11434',
    model_name TEXT DEFAULT 'qwen2.5:7b',
    system_prompt TEXT DEFAULT '你是一个群组智能管家，性格幽默、有问必答、语气简短有力。',
    trigger_on_mention BOOLEAN DEFAULT TRUE,
    trigger_on_reply BOOLEAN DEFAULT TRUE,
    trigger_keywords TEXT DEFAULT '',        -- 逗号分隔的触发关键词 (如 "ai ,小助手 ")，句中包含即触发
    context_enabled BOOLEAN DEFAULT TRUE,
    context_mode TEXT DEFAULT 'user_isolated', -- 'shared' (群共享) 或 'user_isolated' (按人隔离)
    context_limit INTEGER DEFAULT 6,         -- 历史记忆保留轮数
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 10. AI 对话记忆存储表
CREATE TABLE IF NOT EXISTS llm_chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL,                      -- 'user' 或 'assistant'
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 11. 紧急模式与权限控制表 (支撑面板第 6 大模块)
CREATE TABLE IF NOT EXISTS group_emergency_settings (
    group_id INTEGER PRIMARY KEY,
    lockdown_mode BOOLEAN DEFAULT FALSE,     -- 一键防爆群全员禁言锁群开关
    raid_protection BOOLEAN DEFAULT FALSE,   -- 防拉人爆群自动踢出新入群者
    enable_admin_call BOOLEAN DEFAULT TRUE,  -- 允许群成员使用 /admin 或 @admin 呼叫管理员
    notify_admins_dm BOOLEAN DEFAULT FALSE,  -- 触发 /admin 时是否私聊通知管理员
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 12. 管理员与系统操作审计日志表 (支撑面板第 7 大模块)
CREATE TABLE IF NOT EXISTS admin_audit_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    operator_id INTEGER NOT NULL,
    operator_name TEXT NOT NULL,
    action_type TEXT NOT NULL,               -- 例如 'update_captcha', 'lockdown_on', 'ban_user'
    detail TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 13. 广告白名单用户表 (豁免内容安全拦截)
CREATE TABLE IF NOT EXISTS group_whitelist (
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(group_id, user_id),
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 14. 群成员档案表 (成员管理与消息统计)
CREATE TABLE IF NOT EXISTS group_members (
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    first_name TEXT DEFAULT '',
    is_admin BOOLEAN DEFAULT FALSE,
    message_count INTEGER DEFAULT 0,
    last_seen TIMESTAMP,
    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(group_id, user_id),
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 15. 群消息归档表 (消息管理; v5.3 起每群最多 1 万条, 存满整群清空重存)
CREATE TABLE IF NOT EXISTS group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    text TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_group_messages_group_time ON group_messages(group_id, id DESC);

-- 15b. 每日消息计数表 (v5.3: 每日统计不再从归档表数, 改读这张表;
-- 归档清空重存不影响它; day 是 Asia/Shanghai 日期 'YYYY-MM-DD')
CREATE TABLE IF NOT EXISTS group_daily_message_counts (
    group_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, day)
);

-- 16. 关键词自动回复表
CREATE TABLE IF NOT EXISTS keyword_replies (
    reply_id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    keyword TEXT NOT NULL,
    match_type TEXT DEFAULT 'contains',      -- 'contains', 'exact'
    reply_text TEXT NOT NULL,
    enabled BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 17. 定时发送任务表 (每天 HH:MM, 时区 Asia/Shanghai)
CREATE TABLE IF NOT EXISTS scheduled_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    content TEXT NOT NULL,
    send_time TEXT NOT NULL,                 -- 'HH:MM' 24 小时制
    enabled BOOLEAN DEFAULT TRUE,
    last_sent_date TEXT,                     -- 最近一次发送日期 'YYYY-MM-DD'
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 18. 强制订阅配置表
CREATE TABLE IF NOT EXISTS group_force_subscribe (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT FALSE,
    channel TEXT DEFAULT '',                 -- 频道用户名 (如 @xxx) 或频道 ID
    prompt_text TEXT DEFAULT '请先加入指定频道后再发言。',
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- ==================== Batch 2: 积分经济 + 抽奖游戏 + 其余模块 ====================

-- 19. 用户积分余额表
CREATE TABLE IF NOT EXISTS user_points (
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    balance INTEGER DEFAULT 0,
    total_earned INTEGER DEFAULT 0,
    last_signin_date TEXT,                   -- 最近一次签到日期 'YYYY-MM-DD'
    signin_streak INTEGER DEFAULT 0,         -- 连续签到天数
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(group_id, user_id),
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 20. 积分变更日志表 (仅保留 30 天, 由后台任务定期清理)
CREATE TABLE IF NOT EXISTS point_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    delta INTEGER NOT NULL,                  -- 正数=获得, 负数=消费
    reason TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_point_logs_group_time ON point_logs(group_id, id DESC);

-- 21. 积分获取规则表
CREATE TABLE IF NOT EXISTS point_rules (
    rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    trigger_action TEXT NOT NULL,            -- 'first_message' | 'every_message' | 'random_message'
    points INTEGER NOT NULL DEFAULT 1,
    chance INTEGER DEFAULT 100,              -- 仅 random_message 使用: 中奖概率 1-100
    enabled BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 22. 积分系统设置表
CREATE TABLE IF NOT EXISTS point_settings (
    group_id INTEGER PRIMARY KEY,
    alias TEXT DEFAULT '积分',
    daily_max INTEGER DEFAULT 0,             -- 每人每日发言积分上限, 0=不限
    decimals BOOLEAN DEFAULT FALSE,          -- 是否显示小数位 (仅展示)
    auto_clear_inactive BOOLEAN DEFAULT FALSE,
    signin_points INTEGER DEFAULT 10,        -- 签到奖励积分
    streak_bonus_points INTEGER DEFAULT 5,   -- 连续签到>=3 天额外奖励
    enabled BOOLEAN DEFAULT TRUE,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 23. 积分兑换商品表 (用户发送关键词兑换)
CREATE TABLE IF NOT EXISTS point_redemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    keyword TEXT NOT NULL,                   -- 兑换关键词 (群内发送即兑换)
    cost INTEGER NOT NULL DEFAULT 0,         -- 所需积分
    description TEXT DEFAULT '',
    enabled BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 24. 积分兑换记录表
CREATE TABLE IF NOT EXISTS point_redemption_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    redemption_id INTEGER NOT NULL,
    keyword TEXT DEFAULT '',
    cost INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 25. 抽奖活动表
CREATE TABLE IF NOT EXISTS lotteries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    lottery_type TEXT NOT NULL,              -- 'msg_count' | 'msg_rank' | 'signin_count' | 'invite_count' | 'points_scratch' | 'points_timed'
    title TEXT NOT NULL,
    keyword TEXT DEFAULT '抽奖',             -- 参与关键字
    draw_keyword TEXT DEFAULT '开奖',         -- 开奖关键字
    start_at TEXT,                           -- 活动开始时间 (ISO, 可空)
    end_at TEXT,                             -- 活动结束时间 (ISO, 可空, 定时开奖用)
    threshold INTEGER DEFAULT 0,             -- 参与门槛: 发言数 / 排名名次 / 签到天数 / 邀请人数
    draw_mode TEXT DEFAULT 'full',           -- 'full' 满人开奖 | 'timed' 定时开奖
    cost_per_draw INTEGER DEFAULT 0,         -- 刮刮乐每次消耗积分
    max_draws_per_user INTEGER DEFAULT 1,    -- 每人可抽次数 (刮刮乐)
    status TEXT DEFAULT 'active',            -- 'active' | 'ended'
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 26. 抽奖奖品表
CREATE TABLE IF NOT EXISTS lottery_prizes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lottery_id INTEGER NOT NULL,
    prize_name TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 1,        -- 奖品总份数
    drawn INTEGER NOT NULL DEFAULT 0,        -- 已抽出份数
    FOREIGN KEY(lottery_id) REFERENCES lotteries(id) ON DELETE CASCADE
);

-- 27. 抽奖参与记录表
CREATE TABLE IF NOT EXISTS lottery_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lottery_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(lottery_id, user_id),
    FOREIGN KEY(lottery_id) REFERENCES lotteries(id) ON DELETE CASCADE
);

-- 28. 抽奖中奖记录表
CREATE TABLE IF NOT EXISTS lottery_draws (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lottery_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    prize_name TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(lottery_id) REFERENCES lotteries(id) ON DELETE CASCADE
);

-- 28b. 刮刮乐游玩次数记录表 (每次刮算一次, 不受 lottery_entries 唯一约束限制)
CREATE TABLE IF NOT EXISTS lottery_plays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lottery_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(lottery_id) REFERENCES lotteries(id) ON DELETE CASCADE
);

-- 29. 积分竞猜活动表
CREATE TABLE IF NOT EXISTS guesses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    cost_per_bet INTEGER NOT NULL DEFAULT 10,  -- 每次下注消耗积分
    odds_mode TEXT DEFAULT 'prize',           -- 'prize' 奖品模式 | 'odds' 赔率模式
    prize_pool INTEGER DEFAULT 0,             -- 奖品模式: 获胜者平分奖池
    prize_amount INTEGER DEFAULT 0,           -- 奖品模式: 每位获胜者固定奖金 (优先于奖池平分, 0=用奖池平分)
    status TEXT DEFAULT 'active',             -- 'active' | 'closed'
    winning_option_id INTEGER,                -- 中奖选项 ID
    posted_message_id INTEGER,                -- 已发布的竞猜消息 ID
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 30. 竞猜选项表
CREATE TABLE IF NOT EXISTS guess_options (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guess_id INTEGER NOT NULL,
    option_text TEXT NOT NULL,
    odds REAL DEFAULT 2.0,                   -- 赔率模式: 该选项赔率
    FOREIGN KEY(guess_id) REFERENCES guesses(id) ON DELETE CASCADE
);

-- 31. 竞猜下注记录表
CREATE TABLE IF NOT EXISTS guess_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guess_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    option_id INTEGER NOT NULL,
    amount INTEGER NOT NULL DEFAULT 0,       -- 下注积分
    paid_out INTEGER DEFAULT 0,              -- 已派发奖金 (0=未派发)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(guess_id) REFERENCES guesses(id) ON DELETE CASCADE
);

-- 32. 积分骰子游戏设置表
CREATE TABLE IF NOT EXISTS dice_settings (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT FALSE,
    cost_per_round INTEGER DEFAULT 10,       -- 每局消耗积分
    payout_multiplier REAL DEFAULT 2.0,      -- 获胜赔付倍数
    house_cut_percent INTEGER DEFAULT 0,     -- 系统抽成百分比 (仅记录展示)
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 33. 积分骰子游戏记录表
CREATE TABLE IF NOT EXISTS dice_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    cost INTEGER NOT NULL DEFAULT 0,
    user_roll INTEGER DEFAULT 0,
    bot_roll INTEGER DEFAULT 0,
    result TEXT DEFAULT 'lose',              -- 'win' | 'lose' | 'draw'
    payout INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 34. 轮播广告表
CREATE TABLE IF NOT EXISTS rotating_ads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    image_url TEXT DEFAULT '',
    link_url TEXT DEFAULT '',
    text TEXT DEFAULT '',                    -- 广告文案 (无图时使用)
    enabled BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 35. 轮播广告设置表
CREATE TABLE IF NOT EXISTS rotating_ads_settings (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT FALSE,
    interval_minutes INTEGER DEFAULT 60,     -- 轮播间隔 (分钟)
    display_seconds INTEGER DEFAULT 0,       -- 广告展示时长 (秒, 0=不自动删除)
    last_ad_index INTEGER DEFAULT -1,        -- 上次发送的广告下标 (轮询用)
    last_post_at TEXT,                       -- 上次发送时间 (ISO)
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 36. 邀请记录表
CREATE TABLE IF NOT EXISTS invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    inviter_id INTEGER,                      -- 邀请人 (邀请链接创建者, 未知时为 NULL)
    invited_id INTEGER NOT NULL,             -- 被邀请入群者
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(group_id, invited_id),
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 37. 定时关群任务表 (每天 HH:MM-HH:MM 窗口内全员禁言)
CREATE TABLE IF NOT EXISTS scheduled_lockdowns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    start_time TEXT NOT NULL,                -- 'HH:MM'
    end_time TEXT NOT NULL,                  -- 'HH:MM'
    enabled BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 38. 话术关群关键词表
CREATE TABLE IF NOT EXISTS lockdown_keywords (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    keyword TEXT NOT NULL,
    lock_minutes INTEGER DEFAULT 30,         -- 触发后锁群时长 (分钟)
    enabled BOOLEAN DEFAULT TRUE,
    allow_admin_trigger INTEGER DEFAULT 0,   -- 管理员也可触发 (测试用, 默认关: 管理员豁免)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 39. 群锁群状态表 (定时关群/话术关群的锁状态, 与紧急模式互不干扰)
CREATE TABLE IF NOT EXISTS group_lock_state (
    group_id INTEGER PRIMARY KEY,
    locked BOOLEAN DEFAULT FALSE,
    source TEXT DEFAULT '',                  -- 'schedule' | 'keyword'
    locked_until TEXT,                       -- 关键词锁的到期时间 (ISO)
    schedule_id INTEGER,                     -- 定时关群任务 ID
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 40. 退群拉黑开关表
CREATE TABLE IF NOT EXISTS group_leave_ban (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT FALSE,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 41. 用户改名监控开关表
CREATE TABLE IF NOT EXISTS group_rename_watch (
    group_id INTEGER PRIMARY KEY,
    enabled BOOLEAN DEFAULT FALSE,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 42. 群底部按钮表 (群内发送"广告"弹出)
CREATE TABLE IF NOT EXISTS bottom_buttons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    button_text TEXT NOT NULL,
    reply_text TEXT NOT NULL,
    enabled BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 43. 其他设置表 (自动删除服务消息 / 计算器 / 自动查U)
CREATE TABLE IF NOT EXISTS group_misc_settings (
    group_id INTEGER PRIMARY KEY,
    auto_delete_join BOOLEAN DEFAULT TRUE,       -- 自动删除进群消息
    auto_delete_leave BOOLEAN DEFAULT TRUE,      -- 自动删除退群消息
    auto_delete_pinned_notice BOOLEAN DEFAULT TRUE,  -- 自动删除置顶提示消息
    auto_delete_promotion BOOLEAN DEFAULT FALSE, -- 自动删除互推消息
    cancel_channel_pin BOOLEAN DEFAULT FALSE,    -- 取消频道消息置顶
    calculator BOOLEAN DEFAULT FALSE,            -- 计算器 (群内发送算式返回结果)
    auto_check_u BOOLEAN DEFAULT FALSE,          -- 自动查U (发送 TRC20 地址查询余额)
    FOREIGN KEY(group_id) REFERENCES group_settings(group_id) ON DELETE CASCADE
);

-- 44. AI 新闻文章表（RSS 去重，link 唯一）
CREATE TABLE IF NOT EXISTS ai_news_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    link TEXT NOT NULL UNIQUE,
    published_at TEXT DEFAULT '',
    fetched_at TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    sent_breaking INTEGER DEFAULT 0,
    sent_digest INTEGER DEFAULT 0
);

-- 45. AI 新闻每群设置表（不挂 group_settings 外键：默认群可能尚未登记；
--    没行的群 = 不发）
CREATE TABLE IF NOT EXISTS ai_news_settings (
    group_id INTEGER PRIMARY KEY,
    daily_enabled INTEGER DEFAULT 0,
    daily_time TEXT DEFAULT '09:00',
    breaking_enabled INTEGER DEFAULT 0,
    last_digest_date TEXT DEFAULT '',
    breaking_high_signal TEXT DEFAULT '',
    breaking_models TEXT DEFAULT '',
    breaking_events TEXT DEFAULT '',
    max_breaking_per_day INTEGER DEFAULT 50
);

-- 46. AI 新闻发送记录表（按群、按类计突发日限额）
CREATE TABLE IF NOT EXISTS ai_news_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    sent_at TEXT DEFAULT ''
);

-- 47. 机器人私聊欢迎语设置表（单行 id=1；v4.1：欢迎语与按钮可配）
CREATE TABLE IF NOT EXISTS bot_welcome_settings (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    buttons_json TEXT NOT NULL DEFAULT '[]'
);

-- 48. 机器人私聊底部菜单设置表（单行 id=1；v4.1：reply keyboard 菜单可配；
--     v4.7：左下角菜单按钮可配 menu_button_text/menu_button_type）
CREATE TABLE IF NOT EXISTS bot_menu_settings (
    id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    buttons_json TEXT NOT NULL DEFAULT '[]',
    menu_button_text TEXT NOT NULL DEFAULT '启动',
    menu_button_type TEXT NOT NULL DEFAULT 'commands'
);

-- 49. 面板全局文字目录（v4.4：面板运行时读库，改字不用重新部署）
CREATE TABLE IF NOT EXISTS panel_texts (
    key TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    group_label TEXT NOT NULL DEFAULT '',
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
