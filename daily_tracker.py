# -*- coding: utf-8 -*-
"""
每日候选池跟踪表生成器（仪表盘版）
用法:
  python daily_tracker.py                # 用本地 kline_all.csv 生成看板(最近20个交易日)
  python daily_tracker.py --update       # 先从腾讯行情增量更新最近10个交易日数据, 再生成
输出:
  watchlist_tracker.csv  (Excel 可直接打开, 含D1~D5逐日涨幅)
  watchlist_tracker.html (仪表盘: 汇总卡片/红绿着色/逐日走势串/筛选搜索)
逻辑(全部来自前期回测结论):
  入选池: 当日跌幅<=-4% 且 20日内有涨停
  D1确认(放宽口径): 收盘站回D0最低价 + 阳线 + 站回MA5 + 量比>=1 -> 10日内大涨 74.1% (n=1702)
  强确认: + D1收盘位置>0.75 -> 86.0% (n=1041);  顶格: + D0急跌<=-6% -> 89.5% (n=476)
  排雷:   D1确认但当日涨幅<2%(温和反抽) -> 43.0%, 回避
"""
import pandas as pd, numpy as np, sys, json, os, datetime

STK = os.environ.get('STKBT', os.path.dirname(os.path.abspath(__file__)))
CSV = os.path.join(STK, 'kline_all.csv')
POOL = os.path.join(STK, 'pool.csv')
POOL_STAT = {}
SDATA = []
SDATA_D = []
DOUT = None
LASTDATE = ''
CONFIRMED = ['顶格(89%档)', '强确认(86%档)', '确认(74%档)', '排雷回避(43%)']

def fetch_update():
    """增量抓取最近10个交易日日线, 合并进 kline_all.csv (16线程并发)"""
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor
    uni = pd.read_csv(os.path.join(STK, 'universe.csv'))
    codes = uni['code'].tolist()
    old = pd.read_csv(CSV)
    have = set(map(tuple, old[['code','date']].values))
    rows = []

    def fetch_one(code):
        for host in ('https://web.ifzq.gtimg.cn', 'https://proxy.finance.qq.com'):
            try:
                url = f'{host}/appstock/app/fqkline/get?param={code},day,,,10,'
                with urllib.request.urlopen(url, timeout=6) as r:
                    data = json.loads(r.read().decode())
                d = data['data'][code]
                k = d.get('qfqday') or d.get('day') or []
                if k:
                    return k
            except Exception:
                continue
        return None

    from datetime import datetime, timedelta
    now = datetime.now() + timedelta(hours=8)   # GitHub runner 是 UTC, 统一用北京时间
    today = now.strftime('%Y-%m-%d')
    after_close = now.hour >= 15   # 15点前的盘中K线是半根, 只进today_live.csv不污染历史
    live_rows = []
    ok = 0
    with ThreadPoolExecutor(max_workers=16) as ex:
        for i, k in enumerate(ex.map(fetch_one, codes)):
            if k:
                ok += 1
                code = codes[i]
                for bar in k:
                    dt = bar[0].replace('-', '')
                    row = [code, bar[0], float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4]), float(bar[5])]
                    if bar[0] == today and not after_close:
                        live_rows.append(row)
                    elif (code, dt) not in have:
                        rows.append(row)
            if i % 500 == 499:
                print('  fetched %d/%d (ok=%d)' % (i+1, len(codes), ok), flush=True)
    print('抓取成功 %d/%d 只' % (ok, len(codes)), flush=True)
    if rows:
        new = pd.DataFrame(rows, columns=['code','date','open','close','high','low','volume'])
        old = pd.concat([old, new]).drop_duplicates(['code','date']).sort_values(['code','date'])
        old.to_csv(CSV, index=False)
        print('新增 %d 条K线, 数据截止 %s' % (len(rows), old['date'].max()))
    else:
        print('无新增数据')
    if live_rows:
        pd.DataFrame(live_rows, columns=['code','date','open','close','high','low','volume']).to_csv(
            os.path.join(STK, 'today_live.csv'), index=False)
        print('盘中实时数据 %d 条 -> today_live.csv (仅渲染用, 不写入历史)' % len(live_rows))
    else:
        _lp = os.path.join(STK, 'today_live.csv')
        if after_close and os.path.exists(_lp):
            os.remove(_lp)

MIN_CONDS = ['①低位', '②缩量跌得多', '③跌幅收敛', '④K迹象', '⑤日MACD', '⑥放量跌得少', '⑦周K回升', '⑧60分K', '⑨30分K']

def _minute_k_cached(code, kind, upto, cache_dir, timeout=8, last_n=1):
    """分钟KDJ K值: upto='YYYYMMDD' 取该日(含)之前最后一根bar. 带缓存, 失败返回None.
    last_n>1 时返回最近n根K值列表(用于判断回升), 否则返回最新K值float"""
    import json as _json, urllib.request as _u
    os.makedirs(cache_dir, exist_ok=True)
    fn = os.path.join(cache_dir, '%s_%s.json' % (kind, code))
    meta = None
    if os.path.exists(fn):
        try: meta = _json.load(open(fn))
        except Exception: meta = None
    now = datetime.datetime.now() + datetime.timedelta(hours=8)   # 北京时间(云端 runner 为 UTC)
    today = now.strftime('%Y%m%d')
    need_fetch = meta is None
    if meta:
        ft = str(meta.get('t', ''))
        if ft[:8] < upto:
            need_fetch = True
        elif ft[:8] == upto:
            if now.hour >= 15 and ft[8:12] < '1500':
                need_fetch = True   # 缓存是盘中抓的, 收盘后补抓完整
            elif now.hour < 15:
                try:
                    _ct = datetime.datetime.strptime(ft, '%Y%m%d%H%M')
                    _age = (now - _ct).total_seconds()
                    if _age > 180 or _age < -60:
                        need_fetch = True   # 盘中缓存超过3分钟就刷新
                except Exception:
                    need_fetch = True
    if need_fetch:
        for host in ('https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param=',
                     'https://ifzq.gtimg.cn/appstock/app/kline/mkline?param='):
            try:
                with _u.urlopen('%s%s,%s,,,480,' % (host, code, kind), timeout=timeout) as r:
                    d = _json.loads(r.read().decode())
                arr = d['data'][code].get(kind) or []
                rows = [[b[0], float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])]
                        for b in arr if isinstance(b, list) and len(b) >= 6 and b[0][:8] <= today]
                if rows:
                    meta = {'t': now.strftime('%Y%m%d%H%M'), 'bars': rows[-480:]}
                    try: _json.dump(meta, open(fn, 'w'))
                    except Exception: pass
                    break
            except Exception:
                continue
    bars = (meta or {}).get('bars') or []
    rows = [b for b in bars if b[0][:8] <= upto]
    if len(rows) < 10: return None
    c = pd.Series([b[2] for b in rows]); h = pd.Series([b[3] for b in rows]); l = pd.Series([b[4] for b in rows])
    ln = l.rolling(9, min_periods=1).min(); hn = h.rolling(9, min_periods=1).max()
    rsv = ((c - ln) / (hn - ln).replace(0, np.nan) * 100).fillna(50)
    ks = rsv.ewm(alpha=1/3, adjust=False).mean()
    if last_n > 1:
        vals = ks.iloc[-last_n:].tolist()
        return vals if len(vals) == last_n else None
    return float(ks.iloc[-1])

def _precond_col(pool, df, cache_dir, minute_win=10):
    """涨前条件分: 9条体系逐票在D0当日评估(口径=70只已涨票复盘: ①④⑦⑧为标配硬条件).
    返回 'X/9' 字符串; ◆=标配①④⑦⑧全中; *=分钟数据缺失按7条计; ⛔跌停=D0封死跌停或近3日跌停>=2次不计分;
    扣分规则: ④无回升迹象扣1; ⑨30分K>20且不在回升状态扣1(30分K>20但最近一根bar K值上行=回升中, 正常给分不扣), 下限0; ②③两条遇窗口内有跌停日不给分(锁板缩量≠阴跌缩量, 等幅-10%≠跌幅相差不大)"""
    g = df.groupby('code', sort=False)
    low9 = g['low'].transform(lambda s: s.rolling(9, min_periods=1).min())
    high9 = g['high'].transform(lambda s: s.rolling(9, min_periods=1).max())
    rsv = ((df['close'] - low9) / (high9 - low9).replace(0, np.nan) * 100).fillna(50)
    dif = g['close'].transform(lambda s: s.ewm(span=12, adjust=False).mean()) - \
          g['close'].transform(lambda s: s.ewm(span=26, adjust=False).mean())
    dea = dif.groupby(df['code'], sort=False).transform(lambda s: s.ewm(span=9, adjust=False).mean())
    hist = dif - dea
    hi10 = g['high'].transform(lambda s: s.rolling(10, min_periods=1).max())
    A = {c: df[c].values for c in ('chg', 'vrat', 'cpos', 'K', 'pos60')}
    rsv_v, dif_v, dea_v, hist_v = rsv.values, dif.values, dea.values, hist.values
    close_v, hi10_v = df['close'].values, hi10.values
    low_v = df['low'].values
    # 封死跌停: 跌幅<=-9.8% 且 收盘=最低(锁板). 20cm板-20%同样命中; 近似口径, 说明书已注明
    lim_v = (np.asarray(A['chg'] if isinstance(A['chg'], np.ndarray) else df['chg'].values) <= -0.098) & \
            np.isclose(close_v, low_v, rtol=0, atol=1e-4)
    dates_v = df['date'].values
    all_dates = sorted(df['date'].unique())
    min_cut = all_dates[-minute_win] if len(all_dates) >= minute_win else all_dates[0]

    _wk = {}
    def wk_of(code):
        if code in _wk: return _wk[code]
        sub = df[df['code'] == code]
        w = sub.set_index(pd.to_datetime(sub['date'])).resample('W-FRI').agg(
            {'open': 'first', 'close': 'last', 'high': 'max', 'low': 'min'}).dropna(subset=['close'])
        ln = w['low'].rolling(9, min_periods=1).min(); hn = w['high'].rolling(9, min_periods=1).max()
        wkK = (((w['close'] - ln) / (hn - ln).replace(0, np.nan) * 100).fillna(50)).ewm(alpha=1/3, adjust=False).mean()
        difw = w['close'].ewm(span=12, adjust=False).mean() - w['close'].ewm(span=26, adjust=False).mean()
        _wk[code] = (w, wkK, difw - difw.ewm(span=9, adjust=False).mean())
        return _wk[code]

    out = []
    for _, pr in pool.iterrows():
        i = int(pr['_i'])
        # ⛔ 跌停排除: D0封死跌停 或 近3日(D0及前2日)内跌停>=2次 → 连续跌停锁板,
        # 缩量=无人承接而非阴跌蓄势, 不符合"跌透后放量跌得少"体系, 不计分
        if lim_v[i] or (i >= 2 and lim_v[i - 2:i + 1].sum() >= 2):
            out.append('⛔跌停')
            continue
        ok, tot = 0, 9
        pen = 0         # 扣分: ④无回升迹象 / ⑨30分K>20 各扣1(缺了这两条分数要压低)
        std_ok = True   # 标配①④⑦⑧
        def tick(cond, hard=False):
            nonlocal ok, std_ok
            if cond: ok += 1
            if hard and not cond: std_ok = False
        # ① 低位
        tick(bool(A['pos60'][i] <= 0.35), hard=True)
        # ② 缩量跌得多: D0前4日~D0阴跌日量比中位<0.9 且 自10日高点回落>=8%; 窗口内有跌停日不给分(锁板≠阴跌缩量)
        dn = [k for k in range(max(0, i - 4), i + 1) if A['chg'][k] < 0]
        med = np.median([A['vrat'][k] for k in dn]) if dn else np.nan
        cum = close_v[i] / hi10_v[i] - 1 if hi10_v[i] else 0
        tick(bool(pd.notna(med) and med < 0.9 and cum <= -0.08 and not lim_v[max(0, i - 4):i + 1].any()))
        # ③ 跌幅逐日收敛: 涨前连续阴跌(最多4日)|chg|序列不放大(容差0.5pct); 窗口内有跌停日不给分(-10%,-10%不算"相差不大")
        seq = []
        j = i
        while j >= 0 and A['chg'][j] < 0 and len(seq) < 4:
            seq.append(abs(A['chg'][j])); j -= 1
        seq = seq[::-1]
        tick(bool(len(seq) >= 2 and all(seq[k + 1] <= seq[k] + 0.005 for k in range(len(seq) - 1))
                  and not lim_v[j + 1:i + 1].any()))
        # ④ K回升迹象: 收阳/RSV回升/K降幅收敛/尾盘拉回 任一; 不满足扣1分
        sign4 = (A['chg'][i] > 0 or rsv_v[i] > rsv_v[i - 1] or
                 (i >= 2 and (A['K'][i] - A['K'][i - 1]) > (A['K'][i - 1] - A['K'][i - 2])) or
                 A['cpos'][i] >= 0.7)
        tick(bool(sign4), hard=True)
        if not sign4: pen += 1
        # ⑤ 日MACD: 3日内金叉 或 柱回升
        tick(bool((dif_v[i] > dea_v[i] and any(dif_v[k] <= dea_v[k] for k in range(max(0, i - 2), i)))
                  or hist_v[i] > hist_v[i - 1]))
        # ⑥ 放量跌得少: D0量比>=1.2 且 跌幅较前日收敛或尾盘拉回
        tick(bool(A['vrat'][i] >= 1.2 and (A['chg'][i] > A['chg'][i - 1] or A['cpos'][i] >= 0.6)))
        # ⑦ 周K回升: 当周收阳/周K值回升/周MACD柱回升 任一
        try:
            w, wkK, whist = wk_of(pr['code'])
            jj = w.index.get_indexer([pd.Timestamp(dates_v[i])], method='pad')[0]
            sign7 = (w['close'].iloc[jj] > w['open'].iloc[jj] or
                     (jj >= 1 and wkK.iloc[jj] > wkK.iloc[jj - 1]) or
                     (jj >= 1 and whist.iloc[jj] > whist.iloc[jj - 1]))
            tick(bool(jj >= 0 and sign7), hard=True)
        except Exception:
            std_ok = False
        # ⑧⑨ 60分/30分K到位(仅近minute_win个D0日, 其余按7条计)
        has_min = False
        if dates_v[i] >= min_cut:
            try:
                u = dates_v[i].replace('-', '')
                k60 = _minute_k_cached(pr['code'], 'm60', u, cache_dir)
                k30 = _minute_k_cached(pr['code'], 'm30', u, cache_dir)
                if k60 is not None or k30 is not None:
                    has_min = True
                    tick(bool(k60 is not None and k60 <= 20), hard=True)
                    k30s = _minute_k_cached(pr['code'], 'm30', u, cache_dir, last_n=4)
                    k30 = k30s[-1] if isinstance(k30s, list) else k30s
                    ok30 = bool(k30 is not None and k30 <= 20)
                    if not ok30 and isinstance(k30s, list) and len(k30s) >= 2 and k30s[-1] > k30s[-2]:
                        ok30 = True   # ⑨ 30分K>20 但处于回升状态 → 视为到位, 正常给分不扣
                    tick(ok30)
                    if not ok30: pen += 1   # ⑨ 30分K>20 且不在回升 → 扣1分
            except Exception:
                pass
        if not has_min: tot = 7
        s = '%d/%d%s%s' % (max(0, ok - pen), tot, '◆' if std_ok else '', '' if has_min else '*')
        out.append(s)
    return out

def build(days=20):
    df = pd.read_csv(CSV)
    # 叠加盘中实时半根K线(仅本次渲染, 不回写历史CSV)
    _live_p = os.path.join(STK, 'today_live.csv')
    if os.path.exists(_live_p):
        try:
            _live = pd.read_csv(_live_p)
            _live = _live[_live['date'] > df['date'].max()]
            if len(_live):
                df = pd.concat([df, _live], ignore_index=True)
                print('已叠加盘中实时数据 %d 条 (截至 %s)' % (len(_live), _live['date'].max()))
        except Exception:
            pass
    df = df.sort_values(['code','date']).reset_index(drop=True)
    g = df.groupby('code', sort=False)
    df['prev_close'] = g['close'].shift(1)
    df['chg'] = df['close']/df['prev_close'] - 1
    df['prev_low'] = g['low'].shift(1)
    df['lu'] = (df['chg'] >= 0.095).astype(int)
    df['_i'] = np.arange(len(df))
    df['_lu_i'] = np.where(df['lu']==1, df['_i'], np.nan)
    df['_last_lu_i'] = df.groupby('code')['_lu_i'].ffill()
    df['lu_ago'] = df['_i'] - df['_last_lu_i']
    df['ma5'] = g['close'].transform(lambda s: s.rolling(5, min_periods=3).mean())
    df['vol_ma5'] = g['volume'].transform(lambda s: s.shift(1).rolling(5, min_periods=3).mean())
    df['vrat'] = df['volume']/df['vol_ma5']
    df['ma4_d0'] = g['close'].transform(lambda s: s.rolling(4, min_periods=4).mean())
    df['vol_base'] = g['volume'].transform(lambda s: s.rolling(5, min_periods=5).mean())
    df['dn'] = (df['chg'] <= -0.02).astype(int)
    df['dn_run'] = df.groupby('code', sort=False)['dn'].transform(lambda s: s.groupby((s != s.shift()).cumsum()).cumsum())
    df['cpos'] = (df['close']-df['low'])/(df['high']-df['low']).replace(0, np.nan)
    low9 = g['low'].transform(lambda s: s.rolling(9, min_periods=1).min())
    high9 = g['high'].transform(lambda s: s.rolling(9, min_periods=1).max())
    rsv = ((df['close']-low9)/(high9-low9).replace(0, np.nan)*100).fillna(50)
    df['K'] = rsv.groupby(df['code'], sort=False).transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
    df['K_prev'] = df.groupby('code', sort=False)['K'].shift(1)
    # 60日高低区间位置(0=最低,1=最高): 验证高位票有效性用
    low60 = g['low'].transform(lambda s: s.rolling(60, min_periods=20).min())
    high60 = g['high'].transform(lambda s: s.rolling(60, min_periods=20).max())
    df['pos60'] = (df['close']-low60)/(high60-low60).replace(0, np.nan)
    # 换手率%: D0成交量(手)*100 / 流通股本(股). 流通股本=流通市值/现价(腾讯行情, 2026-12-01抓取)
    _fs = pd.read_csv(os.path.join(STK, 'universe.csv'))[['code', 'float_shares_yi']].dropna()
    df['turn'] = df['code'].map(_fs.set_index('code')['float_shares_yi'])
    df['turn_pct'] = df['volume'] / (df['turn'] * 1e4)   # volume(手)→(股): *100 / (fs_yi*1e8) *100
    # 流通市值(亿)=流通股本(亿股)*当日收盘价(历史回放用当日价, 无未来函数)
    df['mcap'] = df['turn'] * df['close']
    # 未来10日大涨(验证列)
    K = 10
    chg_mat = np.column_stack([g['chg'].shift(-k).reindex(df.index).values for k in range(1, K+1)])
    big_mat = chg_mat > 0.06
    df['big10'] = big_mat.any(axis=1)
    df['big_day'] = np.where(big_mat.any(axis=1), big_mat.argmax(axis=1)+1, np.nan)

    last_dates = sorted(df['date'].unique())[-days:]
    # 入池条件(2026-12-27): 00/60开头非ST + 急跌≤-4% + 20日内涨停基因 + D0量比>1 + 换手率3%~10% + 流通市值40~200亿
    _uni = pd.read_csv(os.path.join(STK, 'universe.csv'))[['code', 'name']]
    _stset = set(_uni.loc[_uni['name'].astype(str).str.upper().str.contains('ST'), 'code'])
    pool = df[(df['chg'] <= -0.04) & (df['lu_ago'].notna()) & (df['lu_ago'] <= 20)
              & (df['vrat'] > 1) & (df['turn_pct'] >= 3) & (df['turn_pct'] <= 10)
              & (df['mcap'] >= 40) & (df['mcap'] <= 200)
              & df['code'].str[2:4].isin(['00', '60']) & (~df['code'].isin(_stset))
              & df['date'].isin(last_dates)].copy()
    # D1~D5 逐日: 按 code+_i 对齐(D0后第k个交易日), 双键防跨代码泄漏
    for k in range(1, 6):
        nk = df.copy()
        nk['_i'] = nk['_i'] - k
        cols_k = ['_i', 'code', 'date', 'low', 'open', 'close', 'vrat', 'chg', 'cpos', 'ma5'] if k == 1 \
            else ['_i', 'code', 'date', 'chg']
        nk = nk[cols_k]
        names_k = ['_i', 'code', 'd%d_date' % k] + (
            ['d%d_low' % k, 'd%d_open' % k, 'd%d_close' % k, 'd%d_vrat' % k, 'd%d_chg' % k, 'd%d_cpos' % k, 'd%d_ma5' % k]
            if k == 1 else ['d%d_chg' % k])
        nk.columns = names_k
        pool = pool.merge(nk, on=['code', '_i'], how='left')

    # 滚动核对日: 每只票在df中的最新一行(含盘中实时半根K线), 未确认票自动核对到最新交易日
    _last = df.groupby('code', sort=False).tail(1)
    _last = _last[['_i', 'code', 'date', 'open', 'close', 'low', 'vrat', 'chg', 'cpos', 'ma5']].rename(columns={
        '_i': '_i_last', 'date': 'chk_date', 'open': 'chk_open', 'close': 'chk_close', 'low': 'chk_low',
        'vrat': 'chk_vrat', 'chg': 'chk_chg', 'cpos': 'chk_cpos', 'ma5': 'chk_ma5'})
    pool = pool.merge(_last, on='code', how='left')
    pool['chk_k'] = pool['_i_last'] - pool['_i']   # 0=最新行就是D0(核对日未到), 1=D1, 2=D2...

    nnl = pool['d1_close'] > pool['low']   # 放宽口径: D1收盘站回D0最低价上方
    yang = pool['d1_close'] > pool['d1_open']
    above = pool['d1_close'] > pool['d1_ma5']
    vok = pool['d1_vrat'] >= 1
    combo = nnl & yang & above & vok
    strong = combo & (pool['d1_cpos'] > 0.75)
    top = strong & (pool['chg'] <= -0.06)
    weak = combo & (pool['d1_chg'] < 0.02)
    d1_exist = pool['d1_date'].notna()
    # 滚动核对(核对日在D2~D5): 四项在最新交易日重新核对
    nnl_c = pool['chk_close'] > pool['low']
    yang_c = pool['chk_close'] > pool['chk_open']
    above_c = pool['chk_close'] > pool['chk_ma5']
    vok_c = pool['chk_vrat'] >= 1
    combo_c = nnl_c & yang_c & above_c & vok_c
    strong_c = combo_c & (pool['chk_cpos'] > 0.75)
    top_c = strong_c & (pool['chg'] <= -0.06)
    weak_c = combo_c & (pool['chk_chg'] < 0.02)
    late_ok = (pool['chk_k'] >= 2) & (pool['chk_k'] <= 5) & d1_exist & (~combo)
    pool['信号'] = np.select(
        [~d1_exist,
         d1_exist & weak, d1_exist & top, d1_exist & strong, d1_exist & combo,
         late_ok & weak_c, late_ok & top_c, late_ok & strong_c, late_ok & combo_c],
        ['待确认(D1未到)',
         '排雷回避(43%)', '顶格(89%档)', '强确认(86%档)', '确认(74%档)',
         '排雷回避(43%)', '顶格(89%档)', '强确认(86%档)', '确认(74%档)'],
        default='部分确认,继续观察')
    # 核对日: 已确认票冻结在确认日; 未确认票滚动到最新交易日
    use_d1 = d1_exist & combo
    _d1s = pool['d1_date'].fillna('').astype(str)
    _cks = pool['chk_date'].fillna('').astype(str)
    _ckn = pool['chk_k'].fillna(0).astype(int)
    pool['核对日期'] = np.where(use_d1, _d1s, np.where(_ckn >= 1, _cks, ''))
    pool['核对日'] = np.where(use_d1, 'D1·' + _d1s.str[5:],
                     np.where(_ckn >= 1, 'D' + _ckn.astype(str) + '·' + _cks.str[5:], ''))
    _chk_low = np.where(use_d1, pool['d1_low'], pool['chk_low'])
    _chk_close = np.where(use_d1, pool['d1_close'], pool['chk_close'])
    _chk_vrat = np.where(use_d1, pool['d1_vrat'], pool['chk_vrat'])
    _chk_chg = np.where(use_d1, pool['d1_chg'], pool['chk_chg'])
    _chk_cpos = np.where(use_d1, pool['d1_cpos'], pool['chk_cpos'])
    _m_nnl = np.where(use_d1, np.where(nnl, '√', '×'), np.where(_ckn >= 1, np.where(nnl_c, '√', '×'), '–'))
    _m_yang = np.where(use_d1, np.where(yang, '√', '×'), np.where(_ckn >= 1, np.where(yang_c, '√', '×'), '–'))
    _m_above = np.where(use_d1, np.where(above, '√', '×'), np.where(_ckn >= 1, np.where(above_c, '√', '×'), '–'))
    _m_vok = np.where(use_d1, np.where(vok, '√', '×'), np.where(_ckn >= 1, np.where(vok_c, '√', '×'), '–'))

    pool['状态'] = np.where(d1_exist, 'D1已走完', 'D1待走(关注)')
    # D1收盘价 vs D0预警线: 盘中跑--update时d1_close=当日实时最新价(近似收盘), 收盘后=正式收盘价
    bd = pool['big_day'].astype('Int64')
    is1 = (bd == 1).fillna(False)
    after = 'D1后第' + (bd - 1).astype('Int64').astype(str).replace('<NA>', '?') + '天≥6%'
    pool['验证_后续大涨'] = np.where(pool['big10'].fillna(False) == True,
        np.where(is1, '确认日D1当天≥6%', after), '未出现大涨')

    names = pd.read_csv(os.path.join(STK, 'universe.csv'))[['code','name']]
    pool = pool.merge(names, on='code', how='left')
    pool['优先分'] = ((pool['chg'] <= -0.06).astype(int) + (pool['chg'] <= -0.08).astype(int)
        + (pool['lu_ago'] <= 5).astype(int) + (pool['K'] > 75).astype(int))
    # D0性质判别(全历史n=26608回测): 放量急跌+涨停新鲜=有承接(确认率15.5%), 缩量阴跌=无承接(确认率3.0%)
    pool['D0性质'] = np.select(
        [(pool['vrat'] >= 1.2) & (pool['lu_ago'] <= 2),
         (pool['vrat'] < 0.7)],
        ['偏洗盘', '偏出货'], default='中性')
    # 涨前条件分(9条体系, 口径=70只已涨票复盘: ①④⑦⑧为标配硬条件)
    print('计算涨前条件分(含分钟K缓存抓取, 首次较慢)...', flush=True)
    pool['涨前条件分'] = _precond_col(pool, df, os.path.join(STK, 'min_cache'))
    out = pd.DataFrame({
        'D0日期': pool['date'], '代码': pool['code'], '名称': pool['name'],
        '优先分': pool['优先分'],
        'D0收盘': pool['close'].round(2), 'D0最低价': pool['low'].round(2), 'D0跌幅%': (pool['chg']*100).round(1),
        '今日涨幅%': (pool['chg']*100).round(1), '昨日最低价': pool['prev_low'].round(2), '今日最低价': pool['low'].round(2),
        '涨停距今天数': pool['lu_ago'].astype(int), 'D0量比': pool['vrat'].round(2),
        'D0换手%': pool['turn_pct'].round(2),
        'D0市值(亿)': pool['mcap'].round(1),
        'D0性质': pool['D0性质'],
        '明日MA5参考': pool['ma4_d0'].round(2), '明日量比基准(手)': pool['vol_base'].round(0),
        '连跌天数': pool['dn_run'].astype(int), 'D0_K值': pool['K'].round(0),
        '涨前条件分': pool['涨前条件分'],
        '状态': pool['状态'], '信号': pool['信号'],
        '核对日': pool['核对日'], '核对日期': pool['核对日期'],
        'D1日期': pool['d1_date'],
        '今日收盘(现)': pd.Series(_chk_close, index=pool.index).round(2), 'vs预警线': ((pd.Series(_chk_close, index=pool.index) / pool['low'] - 1) * 100).round(1),
        '①站回D0低': _m_nnl,
        '②阳线': _m_yang,
        '③站回MA5': _m_above,
        '④量比≥1': _m_vok,
        '核对量比': pd.Series(_chk_vrat, index=pool.index).round(2), '核对日涨幅%': (pd.Series(_chk_chg, index=pool.index)*100).round(1),
        '核对日收盘位置': pd.Series(_chk_cpos, index=pool.index).round(2),
        'K位置60日': (pool['pos60']*100).round(0).astype('Int64').astype(str).replace('<NA>', '')+'%',
        'D2涨幅%': (pool['d2_chg']*100).round(1), 'D3涨幅%': (pool['d3_chg']*100).round(1),
        'D4涨幅%': (pool['d4_chg']*100).round(1), 'D5涨幅%': (pool['d5_chg']*100).round(1),
        '验证_后续大涨': pool['验证_后续大涨'],
    }).sort_values(['D0日期','信号','优先分'], ascending=[False, True, False])
    # ---- 多周期 K 值（日K / 60分 / 30分 / 15分 / 5分）：最新 D0 日的票 ----
    out['日K'] = pool['K'].reindex(out.index).round(1)
    out['日K_prev'] = pool['K_prev'].reindex(out.index).round(1)
    _mk_map = [('60分K', 'm60'), ('30分K', 'm30'), ('15分K', 'm15'), ('5分K', 'm5')]
    for _nm, _ in _mk_map:
        out[_nm] = np.nan
        out[_nm + '_prev'] = np.nan
    _ld = out['D0日期'].max()
    _cache_dir = os.path.join(STK, 'min_cache')
    for _i, _r in out[out['D0日期'] == _ld].iterrows():
        _u = str(_ld).replace('-', '')
        for _nm, _kind in _mk_map:
            _vv = _minute_k_cached(_r['代码'], _kind, _u, _cache_dir, last_n=2)
            if _vv and len(_vv) == 2:
                out.at[_i, _nm] = round(_vv[1], 1)
                out.at[_i, _nm + '_prev'] = round(_vv[0], 1)
            elif _vv:
                out.at[_i, _nm] = round(_vv[-1], 1)
    out.to_csv(os.path.join(STK, 'watchlist_tracker.csv'), index=False, encoding='utf-8-sig')
    print('候选 %d 条 (D0事件), 覆盖 %s ~ %s' % (len(out), out['D0日期'].min(), out['D0日期'].max()))
    print(out['信号'].value_counts().to_string())
    return out

def _wk(d):
    return ['周一','周二','周三','周四','周五','周六','周日'][datetime.date(*map(int, d.split('-'))).weekday()]

def _sig_color(sig):
    return {'顶格(89%档)':'#c0392b','强确认(86%档)':'#d35400','确认(74%档)':'#b8860b',
            '排雷回避(43%)':'#7f8c8d','待确认(D1未到)':'#1a5276'}.get(sig, '#5d6d7e')

def _chk(v):
    """确认项符号: 达标=绿点, 未达标=红叉, 未走=灰杠"""
    if v == '√': return '<span style="color:#1e8449;font-weight:700;">●</span>'
    if v == '×': return '<span style="color:#c0392b;font-weight:700;">✗</span>'
    return '<span style="color:#bdc3c7;">–</span>'

def _chg_cell(v, bold=False):
    """涨跌幅单元格: 红涨绿跌(A股习惯)"""
    if pd.isna(v) or v == '':
        return '<td style="padding:3px 7px;color:#bdc3c7;">·</td>'
    c = '#c0392b' if v > 0 else ('#1e8449' if v < 0 else '#7f8c8d')
    fw = 'font-weight:700;' if bold or abs(v) >= 6 else ''
    bg = 'background:#fdf0ef;' if v >= 6 else ('background:#eef7f0;' if v <= -6 else '')
    return '<td style="padding:3px 7px;color:%s;%s%s">%+.1f</td>' % (c, fw, bg, v)

def _path_chips(r):
    """确认后D1~D5逐日走势串"""
    chips = []
    for k in range(1, 6):
        v = r.get('D%d涨幅%%' % k)
        if pd.isna(v):
            chips.append('<span class="chip na">D%d</span>' % k)
        elif v >= 6:
            chips.append('<span class="chip big">D%d %+.1f</span>' % (k, v))
        elif v > 0:
            chips.append('<span class="chip up">D%d %+.1f</span>' % (k, v))
        elif v < 0:
            chips.append('<span class="chip dn">D%d %+.1f</span>' % (k, v))
        else:
            chips.append('<span class="chip flat">D%d 0.0</span>' % k)
    return ''.join(chips)

def _row(r, cols, live=False):
    tds = []
    for col in cols:
        v = None if col == '确认后逐日' else r[col]
        style = 'padding:3px 7px;white-space:nowrap;'
        if col == '信号':
            tds.append('<td style="%s"><b style="color:%s;">%s</b></td>' % (style, _sig_color(v), v))
        elif col == '优先分':
            tds.append('<td style="%s"><b style="color:#c0392b;">%d★</b></td>' % (style, v))
        elif col == 'D0性质':
            m = {'偏洗盘': ('#1e8449', '#eafaf1', '● 偏洗盘'),
                 '偏出货': ('#c0392b', '#fdedec', '▼ 偏出货')}
            if v in m:
                c, bgc, txt = m[v]
                tds.append('<td class="d0px" style="%s"><span style="color:%s;background:%s;border-radius:3px;padding:1px 5px;font-weight:700;font-size:11px;">%s</span></td>' % (style, c, bgc, txt))
            else:
                tds.append('<td class="d0px" style="%s"><span style="color:#7f8c8d;font-size:11px;">中性</span></td>' % style)
        elif col in ('D0最低价', '今日最低价'):
            tds.append('<td style="%s"><b style="color:#c0392b;">%s</b></td>' % (style, v))
        elif col == '今日收盘(现)':
            tds.append('<td class="lv-close" style="%s">%s</td>' % (style, v if pd.notna(v) else '·'))
        elif col == 'vs预警线':
            if pd.isna(v):
                tds.append('<td class="lv-vs" style="%s"><span style="color:#bdc3c7;">–</span></td>' % style)
            elif v <= 0:
                tds.append('<td class="lv-vs" style="%s;background:#fdedec;"><b style="color:#c0392b;">破线</b></td>' % style)
            else:
                tds.append('<td class="lv-vs" style="%s"><b style="color:#1e8449;">+%s%%</b></td>' % (style, v))
        elif col in ('①站回D0低', '②阳线', '③站回MA5', '④量比≥1'):
            tds.append('<td style="%s">%s</td>' % (style, _chk(v)))
        elif col == '涨前条件分':
            s = str(v) if pd.notna(v) else ''
            _n = s.split('/')[0] if '/' in s else '0'
            if '⛔' in s:
                tds.append('<td class="pc" style="%s"><b style="color:#c0392b;">%s</b></td>' % (style, s))
            elif '◆' in s:
                tds.append('<td class="pc" style="%s"><b style="color:#1e8449;">%s</b></td>' % (style, s))
            elif _n.isdigit() and int(_n) >= 6:
                tds.append('<td class="pc" style="%s"><b style="color:#b8860b;">%s</b></td>' % (style, s))
            else:
                tds.append('<td class="pc" style="%s"><span style="color:#95a5a6;">%s</span></td>' % (style, s or '·'))
        elif col == '核对日':
            tds.append('<td style="%s"><b style="color:#1a5276;">%s</b></td>' % (style, v if v else '–'))
        elif col in ('D0跌幅%', '今日涨幅%'):
            tds.append(_chg_cell(v, bold=True))
        elif col in ('核对日涨幅%', 'D2涨幅%', 'D3涨幅%', 'D4涨幅%', 'D5涨幅%'):
            tds.append(_chg_cell(v))
        elif col == '核对日收盘位置':
            ok = pd.notna(v) and v > 0.75
            tds.append('<td style="%s">%s</td>' % (style,
                '<b style="color:#1e8449;">%s ↑</b>' % v if ok else ('%s' % v if pd.notna(v) else '·')))
        elif col == '确认后逐日':
            tds.append('<td style="padding:3px 7px;white-space:nowrap;">%s</td>' % _path_chips(r))
        elif col == '验证_后续大涨':
            hit = '≥6%' in str(v)
            tds.append('<td style="%s">%s</td>' % (style,
                '<b style="color:#c0392b;">%s</b>' % v if hit else '<span style="color:#95a5a6;">%s</span>' % v))
        else:
            tds.append('<td style="%s">%s</td>' % (style, v))
    sig = r['信号']
    star = r['优先分']
    bg = ''
    if sig == '待确认(D1未到)' and star >= 4: bg = 'background:#fdebd0;'
    elif '排雷' in sig: bg = 'background:#f2f4f4;'
    if live:
        tds.append('<td class="lq" style="padding:3px 7px;white-space:nowrap;color:#95a5a6;">…</td>')
    attrs = ''
    if live:
        attrs = ' data-code="%s"' % r['代码']
        base = r['D0最低价'] if 'D0最低价' in r.index else None
        if pd.notna(base):
            attrs += ' data-d0low="%.2f"' % base
        if live == 'd1':
            _cd = str(r.get('核对日期') or '')
            d1d = _cd.replace('-', '') if _cd else ''
            attrs += ' data-d1date="%s"' % d1d
        attrs += ' data-name="%s"' % str(r['名称']).replace('"', '')
    pxv = str(r['D0性质']) if 'D0性质' in r.index else ''
    return '<tr data-star="%d" data-sig="%s" data-px="%s"%s%s>%s</tr>' % (star, sig, pxv, attrs, (' style="%s"' % bg if bg else ''), ''.join(tds))

def _table(cols, rows_df, bg='#fff', live=False):
    thead = ''.join('<th>%s</th>' % c for c in cols)
    if live:
        thead += '<th style="background:#1e8449;">实时价</th>'
    trs = ''.join(_row(r, cols, live=live) for _, r in rows_df.iterrows())
    return '<div class="tw"><table style="background:%s;"><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>' % (bg, thead, trs)

def to_html(out):
    import time as _t
    last = out['D0日期'].max()
    wk = _wk(last)
    rows = out[out['D0日期'] == last].copy()

    def chg_td(v):
        if pd.isna(v):
            return '<td>·</td>'
        c = '#c0392b' if v > 0 else ('#1e8449' if v < 0 else '#7f8c8d')
        return '<td style="color:%s;font-weight:700;">%+.1f</td>' % (c, v)

    def kcell(v, prev):
        if pd.isna(v):
            return '<td>·</td>'
        v = float(v)
        low = v <= 20
        c = '#1e8449' if low else ('#c0392b' if v >= 80 else '#2c3e50')
        ar = ''
        if pd.notna(prev):
            pv = float(prev)
            ar = '↑' if v > pv + 0.05 else ('↓' if v < pv - 0.05 else '→')
        return '<td style="color:%s;%s">%.1f%s</td>' % (c, ('font-weight:700;' if low else ''), v, ar)

    trs = []
    for _, r in rows.sort_values('今日涨幅%', ascending=True).iterrows():
        ks = ''.join([
            kcell(r.get('日K'), r.get('日K_prev')),
            kcell(r.get('60分K'), r.get('60分K_prev')),
            kcell(r.get('30分K'), r.get('30分K_prev')),
            kcell(r.get('15分K'), r.get('15分K_prev')),
            kcell(r.get('5分K'), r.get('5分K_prev')),
        ])
        trs.append(
            '<tr><td>%s</td><td>%s</td>%s%s<td>%.2f</td><td>%.2f</td><td>%.1f</td><td>%.2f</td><td>%.2f</td><td>%.2f</td></tr>' % (
                r['代码'], r['名称'], ks, chg_td(r['今日涨幅%']), r['D0量比'], r['D0换手%'],
                r['D0市值(亿)'], r['昨日最低价'], r['今日最低价'], r['D0收盘']))

    html = r"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=5"><title>急跌候选池看板</title>
<style>
body{font-family:-apple-system,'PingFang SC',sans-serif;margin:16px 20px;color:#2c3e50;font-size:13px;background:#f4f6f7;}
h1{font-size:18px;margin:4px 0 10px;font-weight:600;}
.mktbar{background:#fff;border-radius:8px;padding:10px 12px;margin:6px 0 12px;box-shadow:0 1px 4px rgba(0,0,0,.08);font-size:12px;}
.mkrow{display:flex;align-items:center;gap:14px;flex-wrap:wrap;}
.mkrow+.mkrow{margin-top:6px;padding-top:6px;border-top:1px dashed #e5e8e8;}
.mktag{font-weight:700;color:#1a5276;background:#eaf2f8;border-radius:4px;padding:1px 6px;white-space:nowrap;}
.mkk{white-space:nowrap;background:#f4f6f7;border-radius:4px;padding:2px 8px;}
.cond{color:#7f8c8d;font-size:12px;margin:0 0 8px;}
.wrap{overflow-x:auto;background:#fff;border-radius:8px;box-shadow:0 1px 4px rgba(0,0,0,.08);}
table{border-collapse:collapse;width:100%;font-size:13px;}
th{background:#2c3e50;color:#fff;padding:6px 8px;text-align:left;white-space:nowrap;font-weight:500;}
td{padding:5px 8px;border-bottom:1px solid #eef1f2;white-space:nowrap;}
tbody tr:hover{background:#f8fbfd;}
.fbar{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 8px;}
.fbtn{border:1px solid #cfd8dc;background:#fff;border-radius:16px;padding:5px 12px;font-size:12px;cursor:pointer;color:#34495e;white-space:nowrap;}
.fbtn.on{background:#1a5276;border-color:#1a5276;color:#fff;font-weight:600;}
@keyframes hotblink{0%,100%{background:#fff8e1;}50%{background:#ffe082;}}
tr.hotrow{animation:hotblink 1s infinite;}
tr.hotrow td{border-bottom-color:#ffe082;}
</style></head><body>
<h1>急跌候选池 · 数据截止 __LAST__（__WK__）</h1>
<div class="mktbar" id="mktbar">
<div class="mkrow">
<span class="mktag">大盘实时</span>
<span id="mktIdx">上证 --</span>
<span id="mktFlow">主力净流入 --</span>
<svg id="mktSpark" viewBox="0 0 160 30" width="160" height="30" aria-hidden="true"></svg>
<span id="mktStamp" style="margin-left:auto;color:#95a5a6;font-size:11px;">--</span>
</div>
<div class="mkrow">
<span class="mkk" id="mkK240">日K --</span>
<span class="mkk" id="mkK60">60分 --</span>
<span class="mkk" id="mkK30">30分 --</span>
<span class="mkk" id="mkK15">15分 --</span>
<span class="mkk" id="mkK5">5分 --</span>
</div>
</div>
<p class="cond">筛选条件：00/60开头非ST · 急跌≤-4% · 20日内涨停基因 · 量比&gt;1 · 换手3%~10% · 流通市值40~200亿　｜　最新入池 __N__ 只</p>
<div class="wrap"><table>
<thead><tr><th>代码</th><th>名称</th><th>日K</th><th>60分</th><th>30分</th><th>15分</th><th>5分</th><th>今日涨幅%</th><th>量比</th><th>换手%</th><th>市值(亿)</th><th>昨日最低价</th><th>今日最低价</th><th>收盘</th></tr></thead>
<tbody>__ROWS__</tbody></table></div>
<script>
/* ==== 大盘实时: 上证指数 / 主力净流入 / 60·30·15·5分 KDJ ==== */
var mktTimer=null;
function mktInSession(){var d=new Date(),w=d.getDay();if(w===0||w===6)return false;var m=d.getHours()*100+d.getMinutes();return (m>=925&&m<=1132)||(m>=1258&&m<=1502);}
function mktScript(url){
  return new Promise(function(res){
    var s=document.createElement('script'); s.src=url; var d=false;
    s.onload=s.onerror=function(){ if(d)return; d=true; try{s.remove();}catch(e){} res(); };
    document.head.appendChild(s);
  });
}
function mktQuote(){
  return mktScript('https://qt.gtimg.cn/q=sh000001&_='+Date.now()).then(function(){
    var s=window['v_sh000001']; if(!s) return;
    var p=s.split('~'); if(p.length<35) return;
    var price=parseFloat(p[3]), pct=parseFloat(p[32]), amt=parseFloat(p[37])/1e4;
    var c=pct>0.001?'#c0392b':(pct<-0.001?'#1e8449':'#566573'), sg=pct>0.001?'+':'';
    document.getElementById('mktIdx').innerHTML='<b style="font-size:15px;color:'+c+';">上证 '+price.toFixed(2)+'</b> <b style="color:'+c+';">'+sg+pct.toFixed(2)+'%</b> <span style="color:#7f8c8d;font-size:11px;">高'+p[33]+' 低'+p[34]+(isFinite(amt)?' 额'+amt.toFixed(0)+'亿':'')+'</span>';
  });
}
function mktFlow(){
  window.mktFlowCb=function(j){
    try{
      var d=j.data.diff[0], v=(+d.f62)/1e8, p=+d.f184;
      var c=v>0?'#c0392b':(v<0?'#1e8449':'#566573');
      document.getElementById('mktFlow').innerHTML='主力净流入 <b style="color:'+c+';">'+(v>0?'+':'')+v.toFixed(1)+'亿</b> <span style="font-size:11px;color:#7f8c8d;">('+(p>0?'+':'')+p.toFixed(2)+'%)</span>';
    }catch(e){}
  };
  return mktScript('https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2&secids=1.000001&fields=f2,f3,f62,f184&cb=mktFlowCb&_='+Date.now());
}
function mktKdjCalc(rows){
  var K=50,D=50,arr=[];
  for(var i=0;i<rows.length;i++){
    var s=Math.max(0,i-8), hn=-1e9, ln=1e9, j;
    for(j=s;j<=i;j++){ var h=+rows[j].high, l=+rows[j].low; if(h>hn)hn=h; if(l<ln)ln=l; }
    var rsv = hn===ln ? 50 : (+rows[i].close-ln)/(hn-ln)*100;
    K=K*2/3+rsv/3; D=D*2/3+K/3;
    arr.push({k:K,d:D});
  }
  return arr;
}
function mktKdjTxt(a){
  if(!a||a.length<2) return '--';
  var x=a[a.length-1], y=a[a.length-2];
  var tag=x.k<=20?' 低位':(x.k>=80?' 高位':'');
  var dir=x.k>y.k+0.05?'↑':(x.k<y.k-0.05?'↓':'→');
  var cr=(y.k<=y.d&&x.k>x.d)?' 金叉':((y.k>=y.d&&x.k<x.d)?' 死叉':'');
  var c=x.k>x.d?'#c0392b':'#1e8449';
  return '<span style="color:#7f8c8d;">K</span> <b style="color:'+c+';">'+x.k.toFixed(1)+'</b> <span style="color:#7f8c8d;">D</span> '+x.d.toFixed(1)+' '+dir+tag+cr;
}
function mktKdjOne(sc){
  var nm='__mk'+sc;
  var url='https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20'+nm+'=/CN_MarketDataService.getKLineData?symbol=sh000001&scale='+sc+'&ma=no&datalen=120&_='+Date.now();
  return mktScript(url).then(function(){
    var rows=window[nm];
    if(!rows||!rows.length) return;
    var a=mktKdjCalc(rows), el=document.getElementById('mkK'+sc);
    if(el) el.innerHTML=(sc==240?'日K ':sc+'分 ')+mktKdjTxt(a);
    if(sc===5) mktSpark(rows);
  });
}
function mktSpark(rows){
  try{
    var day=rows[rows.length-1].day.slice(0,10), pts=[], i;
    for(i=0;i<rows.length;i++) if(rows[i].day.slice(0,10)===day) pts.push(+rows[i].close);
    if(pts.length<2) return;
    var mn=Math.min.apply(null,pts), mx=Math.max.apply(null,pts), rng=(mx-mn)||1, xy=[];
    for(i=0;i<pts.length;i++){ var x=i/(pts.length-1)*160, y=28-(pts[i]-mn)/rng*24; xy.push(x.toFixed(1)+','+y.toFixed(1)); }
    var col=pts[pts.length-1]>=pts[0]?'#c0392b':'#1e8449';
    document.getElementById('mktSpark').innerHTML='<polyline fill="none" stroke="'+col+'" stroke-width="1.5" points="'+xy.join(' ')+'"/>';
  }catch(e){}
}
function mktRefresh(){
  try{ mktQuote(); mktFlow(); [240,60,30,15,5].forEach(function(sc){ mktKdjOne(sc); }); }catch(e){}
  var d=new Date(), pad=function(n){ return ('0'+n).slice(-2); };
  var st=document.getElementById('mktStamp'); if(st) st.textContent='更新 '+pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds());
  clearTimeout(mktTimer);
  mktTimer=setTimeout(mktRefresh, mktInSession()?20000:120000);
}
setTimeout(mktRefresh, 300);

/* 到位筛选Tab: 点击只看对应类别 */
function fset(f, btn){
  document.querySelectorAll('.fbtn').forEach(function(b){ b.classList.remove('on'); });
  btn.classList.add('on');
  document.querySelectorAll('#tk tbody tr').forEach(function(tr){
    tr.style.display = (f === 'all' || tr.getAttribute('data-' + f) === '1') ? '' : 'none';
  });
}
</script>
</body></html>""" \
        .replace('__LAST__', last).replace('__WK__', wk) \
        .replace('__N__', str(len(rows))).replace('__ROWS__', ''.join(trs))
    open(os.path.join(STK, 'watchlist_tracker.html'), 'w').write(html)
    open(os.path.join(STK, 'index.html'), 'w').write(html)
    print('看板已生成 watchlist_tracker.html')

# ================= 新选股逻辑：日K刚到位 / 日K刚启动（2026-12-27） =================
def _minute_bars(code, kind, upto, cache_dir, timeout=8):
    import json as _json, urllib.request as _u
    os.makedirs(cache_dir, exist_ok=True)
    fn = os.path.join(cache_dir, '%s_%s.json' % (kind, code))
    meta = None
    if os.path.exists(fn):
        try: meta = _json.load(open(fn))
        except Exception: meta = None
    now = datetime.datetime.now() + datetime.timedelta(hours=8)   # 北京时间(云端 runner 为 UTC)
    today = now.strftime('%Y%m%d')
    need_fetch = meta is None
    if meta:
        ft = str(meta.get('t', ''))
        if ft[:8] < upto:
            need_fetch = True
        elif ft[:8] == upto:
            if now.hour >= 15 and ft[8:12] < '1500':
                need_fetch = True   # 收盘后补抓完整bar
            elif now.hour < 15:
                try:
                    _ct = datetime.datetime.strptime(ft, '%Y%m%d%H%M')
                    _age = (now - _ct).total_seconds()
                    if _age > 180 or _age < -60:
                        need_fetch = True   # 盘中缓存超过3分钟就刷新
                except Exception:
                    need_fetch = True
    if need_fetch:
        for host in ('https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param=',
                     'https://ifzq.gtimg.cn/appstock/app/kline/mkline?param='):
            try:
                with _u.urlopen('%s%s,%s,,,480,' % (host, code, kind), timeout=timeout) as r:
                    d = _json.loads(r.read().decode())
                arr = d['data'][code].get(kind) or []
                rows = [[b[0], float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])]
                        for b in arr if isinstance(b, list) and len(b) >= 6 and b[0][:8] <= today]
                if rows:
                    meta = {'t': now.strftime('%Y%m%d%H%M'), 'bars': rows[-480:]}
                    try: _json.dump(meta, open(fn, 'w'))
                    except Exception: pass
                    break
            except Exception:
                continue
    bars = (meta or {}).get('bars') or []
    return [b for b in bars if b[0][:8] <= upto]


def _main_flow_batch(codes, last_date, timeout=8):
    """东财个股当日主力资金(净流入额元, 净占比%, 日期). 多线程+双域名重试+本地缓存兜底."""
    import urllib.request as _u, json as _json, concurrent.futures as _cf, time as _t
    cfile = os.path.join(STK, 'mainflow_cache.json')
    cache = {}
    if os.path.exists(cfile):
        try:
            cache = _json.load(open(cfile))
        except Exception:
            cache = {}
    def _fetch(code):
        secid = ('1.' if str(code).startswith('sh') else '0.') + str(code)[2:]
        path = ('/api/qt/stock/fflow/daykline/get?lmt=10&klt=101&secid=%s'
                '&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57'
                '&ut=fa5fd1943c7b386f172d6893dbfba10b' % secid)
        for host in ('https://push2.eastmoney.com', 'https://push2his.eastmoney.com'):
            for _att in range(2):
                try:
                    req = _u.Request(host + path, headers={'User-Agent': 'Mozilla/5.0',
                                                            'Referer': 'https://quote.eastmoney.com/'})
                    j = _json.loads(_u.urlopen(req, timeout=timeout).read().decode('utf-8', 'ignore'))
                    ks = (j.get('data') or {}).get('klines') or []
                    for kl in reversed(ks):
                        pp = kl.split(',')
                        if len(pp) >= 7 and pp[0] == last_date:
                            return (float(pp[1]), float(pp[6]), pp[0], True)
                    break  # 请求成功但日期不匹配, 不重试
                except Exception:
                    _t.sleep(0.4)
        return None
    def _sina(code):
        # 备用源: 新浪资金流(主力=超大单r0+大单r1 净额; 占比=主力/成交额)
        try:
            u = 'https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssi_ssfx_flzjtj?daima=' + str(code)
            rq = _u.Request(u, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn/'})
            j = _json.loads(_u.urlopen(rq, timeout=timeout).read().decode('utf-8', 'ignore'))
            main = (float(j['r0_in']) - float(j['r0_out'])) + (float(j['r1_in']) - float(j['r1_out']))
            amt = float(j.get('volume') or 0) * float(j.get('trade') or 0)
            pct = (main / amt * 100) if amt > 0 else np.nan
            return (main, pct, str(last_date), True)
        except Exception:
            return None
    def _one(code):
        got = _fetch(code)
        if got:
            return code, got
        got2 = _sina(code)
        if got2:
            return code, got2
        c = cache.get(code) or {}
        if str(c.get('d', '')) == str(last_date):
            return code, (float(c.get('a')), float(c.get('p')), c.get('d'), False)
        return code, (np.nan, np.nan, '', False)
    res, fresh = {}, {}
    if not len(codes):
        return res
    with _cf.ThreadPoolExecutor(max_workers=6) as ex:
        for c, v in ex.map(_one, list(codes)):
            res[c] = (v[0], v[1], v[2])
            if len(v) > 3 and v[3]:
                fresh[c] = {'d': v[2], 'a': v[0], 'p': v[1]}
    if fresh:
        cache.update(fresh)
        try:
            _json.dump(cache, open(cfile, 'w'))
        except Exception:
            pass
    return res


def _minute_kd_cci(code, kind, upto, cache_dir, timeout=8):
    """分钟周期: 返回 (K,D,K前值,D前值,CCI,CCI前值); 数据不足返回None"""
    rows = _minute_bars(code, kind, upto, cache_dir, timeout)
    if len(rows) < 20:
        return None
    c = pd.Series([b[2] for b in rows]); h = pd.Series([b[3] for b in rows]); l = pd.Series([b[4] for b in rows])
    ln = l.rolling(9, min_periods=1).min(); hn = h.rolling(9, min_periods=1).max()
    rsv = ((c - ln) / (hn - ln).replace(0, np.nan) * 100).fillna(50)
    ks = rsv.ewm(alpha=1/3, adjust=False).mean()
    ds = ks.ewm(alpha=1/3, adjust=False).mean()
    tp = (h + l + c) / 3
    ma = tp.rolling(14, min_periods=14).mean()
    md = tp.rolling(14, min_periods=14).apply(lambda x: float(np.abs(x - x.mean()).mean()), raw=True)
    cci = (tp - ma) / (0.015 * md.replace(0, np.nan))
    i = len(rows) - 1
    def _v(s, j):
        return float(s.iloc[j]) if pd.notna(s.iloc[j]) else np.nan
    return (_v(ks, i), _v(ds, i), _v(ks, i-1), _v(ds, i-1), _v(cci, i), _v(cci, i-1))


def build_dietou(df, last, _uni):
    """跌透页(2026-12-29 新增): 今日收盘创20日新低(较前20日最低收盘跌破1%) + 六维打分>=4
       + 流通市值40~200亿 + 00/60开头非ST; 不卡换手率(跌透=缩量, 换手自然只有1%上下)
       六维: 缩量 / 跌在减 / CCI背离 / K拐头 / 有承接 / 跌幅温和"""
    import concurrent.futures as _cf
    _nm_uni = _uni.set_index('code')['name'].to_dict()
    _d = df.sort_values(['code', 'date'])
    _dates = sorted(_d['date'].unique())
    _cut = _dates[-60] if len(_dates) >= 60 else _dates[0]
    _d = _d[_d['date'] >= _cut]
    _recs = []
    for _c, _g in _d.groupby('code', sort=False):
        if not (_c.startswith('sh60') or _c.startswith('sz00')):
            continue
        _n0 = _nm_uni.get(_c, '')
        if (not _n0) or ('ST' in str(_n0).upper()) or ('退' in str(_n0)):
            continue
        _cl = _g['close'].values.astype(float); _hi = _g['high'].values.astype(float)
        _lo = _g['low'].values.astype(float); _op = _g['open'].values.astype(float)
        _vo = _g['volume'].values.astype(float)
        _kk = _g['K'].values.astype(float); _kp = _g['K_prev'].values.astype(float)
        _dv = _g['D'].values.astype(float); _dvp = _g['D_prev'].values.astype(float)
        if len(_cl) < 40 or np.isnan(_kk[-1]) or np.isnan(_kp[-1]):
            continue
        _nl = [j for j in range(20, len(_cl)) if _cl[j] < _cl[j-20:j].min() * 0.99]
        if (not _nl) or _nl[-1] != len(_cl) - 1:
            continue
        _tp = (_hi + _lo + _cl) / 3.0
        _stp = pd.Series(_tp)
        _ma = _stp.rolling(14, min_periods=14).mean()
        _md = _stp.rolling(14, min_periods=14).apply(lambda x: float(np.abs(x - x.mean()).mean()), raw=True)
        _cci = ((_stp - _ma) / (0.015 * _md.replace(0, np.nan))).values
        _pct = (_cl[-1] / _cl[-2] - 1) * 100
        _pctp = (_cl[-2] / _cl[-3] - 1) * 100
        if _pct <= -5:      # 跌停/暴跌砸出来的不算跌透
            continue
        _v5 = _vo[-6:-1].mean(); _v20 = _vo[-21:-1].mean()
        _vr5 = _vo[-1] / _v5 if _v5 else 0
        _vr20 = _vo[-1] / _v20 if _v20 else 0
        _pos = (_cl[-1] - _lo[-1]) / (_hi[-1] - _lo[-1]) if _hi[-1] > _lo[-1] else .5
        _body = abs(_cl[-1] - _op[-1]); _lsh = min(_cl[-1], _op[-1]) - _lo[-1]
        _K, _Kp, _D = _kk[-1], _kp[-1], _dv[-1]
        _pcci = _cci[_nl[-2]] if len(_nl) >= 2 else np.nan
        _s1 = (_vr5 <= 0.75) or (_vr20 < 0.8)
        _s2 = (_pct > _pctp) or (_lo[-1] > _lo[-2])
        _s3 = ((not np.isnan(_pcci)) and _cci[-1] > _pcci + 5) or ((not np.isnan(_cci[-2])) and _cci[-2] < -100 <= _cci[-1])
        _s4 = (_K <= 20 and _K > _Kp) or (_K <= 25 and _K > _Kp and _K > _D)
        _s5 = (_pos >= 0.4) or (_lsh >= _body and _lsh > 0)
        _s6 = _pct > -3
        _flags = [_s1, _s2, _s3, _s4, _s5, _s6]
        _sc = int(sum(1 for x in _flags if x))
        _mc = float(_g['mcap'].values[-1])
        if _sc < 4 or not (40 <= _mc <= 200):
            continue
        _dims = '+'.join([x for x, b in zip(['缩量', '跌在减', 'CCI背离', 'K拐头', '有承接', '跌幅温和'], _flags) if b])
        _nl_txt = '、'.join(str(x)[5:] for x in _g['date'].values[_nl[-4:]])
        _recs.append({
            '日期': str(last), '代码': _c, '名称': _n0, '分类': '跌透 %d/6' % _sc, '周K分类': '',
            '评分': _sc, '维度': _dims, '创新低日': _nl_txt,
            '周K': np.nan, '周K_D': np.nan, '周K_prev': np.nan, '周K_Dprev': np.nan,
            '日K': round(float(_K), 1), '日K_D': round(float(_D), 1),
            '日K_prev': round(float(_Kp), 1), '日K_Dprev': round(float(_dvp[-1]), 1),
            '日CCI': round(float(_cci[-1]), 1), '日CCI_prev': round(float(_cci[-2]), 1),
            '今日涨幅%': round(float(_pct), 2), '换手%': round(float(_g['turn_pct'].values[-1]), 2),
            '量比': round(float(_g['vrat'].values[-1]), 2), '市值(亿)': round(_mc, 1),
            '昨日最低价': round(float(_g['prev_low'].values[-1]), 2),
            '今日最低价': round(float(_lo[-1]), 2), '收盘': round(float(_cl[-1]), 2),
        })
    if not _recs:
        return pd.DataFrame(), []
    dout = pd.DataFrame(_recs).sort_values(['评分', '今日涨幅%'], ascending=[False, False]).reset_index(drop=True)
    _codes = dout['代码'].tolist()
    # 周K
    try:
        _sub = df[df['code'].isin(set(_codes))][['code', 'date', 'high', 'low', 'close']].copy()
        _sub['_wk'] = pd.to_datetime(_sub['date']).dt.to_period('W-FRI')
        _w = _sub.groupby(['code', '_wk'], sort=True).agg(high=('high', 'max'), low=('low', 'min'), close=('close', 'last')).reset_index()
        _w = _w.sort_values(['code', '_wk']).reset_index(drop=True)
        _wg = _w.groupby('code', sort=False)
        _wln = _wg['low'].transform(lambda s: s.rolling(9, min_periods=1).min())
        _whn = _wg['high'].transform(lambda s: s.rolling(9, min_periods=1).max())
        _wrsv = ((_w['close'] - _wln) / (_whn - _wln).replace(0, np.nan) * 100).fillna(50)
        _w['wK'] = _wrsv.groupby(_w['code']).transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
        _w['wD'] = _w.groupby('code')['wK'].transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
        _w['wKp'] = _w.groupby('code')['wK'].shift(1)
        _w['wDp'] = _w.groupby('code')['wD'].shift(1)
        _wl = _w.groupby('code').tail(1).set_index('code')
        dout['周K'] = dout['代码'].map(_wl['wK']).round(1)
        dout['周K_D'] = dout['代码'].map(_wl['wD']).round(1)
        dout['周K_prev'] = dout['代码'].map(_wl['wKp']).round(1)
        dout['周K_Dprev'] = dout['代码'].map(_wl['wDp']).round(1)
    except Exception as _e:
        print('跌透周K失败', _e, flush=True)
    # 分钟 K/D/CCI
    kinds = [('120分K', 'm120'), ('60分K', 'm60'), ('30分K', 'm30'), ('15分K', 'm15'), ('5分K', 'm5')]
    upto = str(last).replace('-', '')
    cdir = os.path.join(STK, 'min_cache')
    res = {}

    def _job(_c):
        return _c, {nm: _minute_kd_cci(_c, kd, upto, cdir) for nm, kd in kinds}

    with _cf.ThreadPoolExecutor(max_workers=10) as ex:
        for _c, _rr in ex.map(_job, _codes):
            res[_c] = _rr
    for nm, _kd in kinds:
        dout[nm] = [res[c][nm][0] if res[c][nm] else np.nan for c in _codes]
        dout[nm + '_D'] = [res[c][nm][1] if res[c][nm] else np.nan for c in _codes]
        dout[nm + '_prev'] = [res[c][nm][2] if res[c][nm] else np.nan for c in _codes]
        dout[nm + '_Dprev'] = [res[c][nm][3] if res[c][nm] else np.nan for c in _codes]
        cc = nm[:-1] + 'CCI'
        dout[cc] = [res[c][nm][4] if res[c][nm] else np.nan for c in _codes]
        dout[cc + '_prev'] = [res[c][nm][5] if res[c][nm] else np.nan for c in _codes]
    # 当日主力资金
    _mf = _main_flow_batch(_codes, str(last))
    dout['主力净流入'] = [float(_mf.get(c, (np.nan, np.nan, ''))[0]) for c in _codes]
    dout['主力净占比'] = [float(_mf.get(c, (np.nan, np.nan, ''))[1]) for c in _codes]
    print('跌透页: 今日创新低+6维>=4+市值40~200亿 → %d 只' % len(dout), flush=True)
    # 前端实时数据包
    _dser = {}
    _dsub = df[df['code'].isin(set(_codes))].sort_values(['code', 'date'])
    for _c, _gg in _dsub.groupby('code', sort=False):
        _gg = _gg.tail(70)
        _dser[_c] = [[round(float(h), 3), round(float(l), 3), round(float(cc2), 3)]
                     for h, l, cc2 in zip(_gg['high'], _gg['low'], _gg['close'])]
    _sd = []
    for _, _r in dout.iterrows():
        _c = _r['代码']
        _item = {
            'code': _c, 'name': str(_r['名称']), 'cat': str(_r['分类']), 'wcat': '新低 ' + str(_r['创新低日']),
            'sc': int(_r['评分']), 'ni': str(_r['创新低日']), 'dim': str(_r['维度']),
            'chg': float(_r['今日涨幅%']), 'turn': float(_r['换手%']), 'vr': float(_r['量比']),
            'mcap': float(_r['市值(亿)']), 'plow': float(_r['昨日最低价']),
            'low': float(_r['今日最低价']), 'close': float(_r['收盘']),
            'wk': [float(_r['周K']) if pd.notna(_r['周K']) else None,
                   float(_r['周K_D']) if pd.notna(_r['周K_D']) else None,
                   float(_r['周K_prev']) if pd.notna(_r['周K_prev']) else None,
                   float(_r['周K_Dprev']) if pd.notna(_r['周K_Dprev']) else None],
            'mf': [None if pd.isna(_r['主力净流入']) else float(_r['主力净流入']),
                   None if pd.isna(_r['主力净占比']) else float(_r['主力净占比'])],
            'd': _dser.get(_c, []),
        }
        for _nm, _kd in kinds:
            try:
                _bars = _minute_bars(_c, _kd, upto, cdir) or []
                _bars = _bars[-70:]
                _item[_kd] = [[round(float(b[3]), 3), round(float(b[4]), 3), round(float(b[2]), 3)] for b in _bars]
            except Exception:
                _item[_kd] = []
        _sd.append(_item)
    try:
        json.dump(_sd, open(os.path.join(STK, 'sdata_dietou.json'), 'w'), ensure_ascii=False)
    except Exception:
        pass
    try:
        dout.to_csv(os.path.join(STK, 'dietou_tracker.csv'), index=False, encoding='utf-8-sig')
    except Exception:
        pass
    return dout, _sd


def to_html_dietou(dout):
    """跌透独立页 dietou.html (与主页同一套卡片/表格/实时刷新; 分类列显示「跌透 5/6」+ 新低日期)"""
    n = len(dout)
    last = str(dout['日期'].max()) if n else LASTDATE
    wk = _wk(last) if last else ''

    def _cnt(col, thr):
        if not n or col not in dout:
            return 0
        return int((pd.to_numeric(dout[col], errors='coerce') <= thr).sum())

    n30 = _cnt('30分K', 20); n60 = _cnt('60分K', 20); n15 = _cnt('15分K', 20); n5 = _cnt('5分K', 20)
    nx30 = 0
    if n and '30分K_prev' in dout:
        nx30 = int((((pd.to_numeric(dout['30分K_prev'], errors='coerce') <= pd.to_numeric(dout['30分K_Dprev'], errors='coerce')) &
                     (pd.to_numeric(dout['30分K'], errors='coerce') > pd.to_numeric(dout['30分K_D'], errors='coerce')))).fillna(False).sum())
    n5s = int((dout['评分'] >= 5).sum()) if n else 0
    _sd_json = json.dumps(SDATA_D, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    _script = _script_html(_sd_json, last.replace('-', ''), '<script>window.BALL="跌透";window.DT60=1;</script>')
    _empty = '' if n else '<div class="card" style="text-align:center;color:#8b93a1;">今日无符合条件的跌透票</div>'
    html = _DT_HTML \
        .replace('__LAST__', last).replace('__WK__', wk) \
        .replace('__N__', str(n)).replace('__N5S__', str(n5s)) \
        .replace('__N30__', str(n30)).replace('__N60__', str(n60)).replace('__N15__', str(n15)) \
        .replace('__N5__', str(n5)).replace('__NX30__', str(nx30)) \
        .replace('__EMPTY__', _empty) \
        .replace('__SCRIPT__', _script)
    open(os.path.join(STK, 'dietou.html'), 'w', encoding='utf-8').write(html)
    print('跌透页已生成 dietou.html (%d 只)' % n)


_DT_HTML = r"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=5"><title>跌透·超卖卖压衰竭选股</title>
<style>
*{box-sizing:border-box;}
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;margin:0;padding:12px 12px 24px;color:#e6eaf0;font-size:13px;background:#0f1117;}
.wrap{max-width:560px;margin:0 auto;}
h1{font-size:16px;margin:2px 0 8px;font-weight:600;color:#e6eaf0;}
h1 small{color:#8b93a1;font-weight:400;font-size:12px;}
.tabs{display:flex;gap:6px;margin:0 0 10px;flex-wrap:wrap;}
.tab{font-size:12.5px;text-decoration:none;padding:5px 14px;border-radius:16px;border:1px solid #2a2e37;color:#cfd6e0;background:#1c1f26;}
.tab.on{background:#2f3b52;border-color:#3d4b66;color:#fff;font-weight:700;}
.mktbar{background:#1c1f26;border:1px solid #2a2e37;border-radius:10px;padding:8px 10px;margin:6px 0 10px;font-size:12px;color:#cfd6e0;}
.mkrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.mkrow+.mkrow{margin-top:6px;padding-top:6px;border-top:1px dashed #2a2e37;}
.mktag{font-weight:700;color:#8fb8de;background:#1f2a3a;border-radius:4px;padding:1px 6px;white-space:nowrap;}
.mkk{white-space:nowrap;background:#242833;border-radius:4px;padding:2px 7px;}
.cond{color:#8b93a1;font-size:11px;line-height:1.5;margin:0 0 8px;}
.fbar{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 10px;}
.fbtn{border:1px solid #2a2e37;background:#1c1f26;border-radius:14px;padding:4px 10px;font-size:12px;cursor:pointer;color:#cfd6e0;white-space:nowrap;}
.fbtn.on{background:#2f3b52;border-color:#3d4b66;color:#fff;font-weight:600;}
.card{background:#1c1f26;border:1px solid #262a33;border-radius:12px;padding:10px 12px;margin:0 0 10px;}
.card .top{display:flex;align-items:center;gap:6px;flex-wrap:wrap;}
.star{color:#f1c40f;font-size:15px;display:none;}
.nm{font-size:15px;font-weight:700;color:#fff;}
.cd{color:#8b93a1;font-size:12px;}
.bd{font-size:11px;border:1px solid #2f3a4a;border-radius:4px;padding:1px 5px;color:#9fb6cf;background:rgba(255,255,255,.03);white-space:nowrap;line-height:1.5;}
.chg{margin-left:auto;font-size:17px;font-weight:700;}
.chg.up{color:#f05a5a;} .chg.dn{color:#2ecc71;} .chg.flat{color:#8b93a1;}
.hbs{display:flex;flex-wrap:wrap;gap:5px 6px;margin-top:6px;}
.hb{display:inline-flex;flex-direction:column;align-items:center;line-height:1.3;padding:1px 6px 2px;border-radius:6px;border:1px solid #5c4a12;background:rgba(241,196,15,.10);white-space:nowrap;}
.hb-t{font-size:11px;font-weight:700;color:#f1c40f;}
.hb-c{font-size:10.5px;color:#8b93a1;}
.mid{display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:7px;font-size:12px;color:#cfd6e0;align-items:flex-start;}
.kitem{display:flex;flex-direction:column;line-height:1.35;white-space:nowrap;}
.kl i{font-style:normal;color:#8b93a1;}
.kl b{font-weight:600;}
.kl em{font-style:normal;}
.kl s{text-decoration:none;}
.kc{font-size:10.5px;color:#8b93a1;margin-top:1px;}
.mk{white-space:nowrap;}
.mk i{font-style:normal;color:#8b93a1;}
.mk b{font-weight:600;}
.mk em{font-style:normal;}
.mk s{text-decoration:none;}
.mk.done{background:rgba(241,196,15,.07);border-radius:4px;padding:0 4px;}
.mk .cci{margin-left:3px;font-size:11px;color:#8b93a1;}
.mk .cci s{text-decoration:none;}
.bot{display:flex;flex-wrap:wrap;gap:4px 12px;margin-top:6px;font-size:11.5px;color:#8b93a1;}
.bot b{color:#cfd6e0;font-weight:600;}
.tagf{color:#f1c40f;font-size:11px;}
.mf b{font-weight:700;}
.mf s{text-decoration:none;font-size:10.5px;color:#8b93a1;margin-left:3px;}
.mf.pos b{color:#f05a5a;}.mf.neg b{color:#2ecc71;}.mf.flat b{color:#8b93a1;}
@keyframes hotblink{0%,100%{background:#1c1f26;border-color:#262a33;}50%{background:#3a3220;border-color:#8a6d1a;}}
.card.hot{animation:hotblink 1.1s infinite;border-left:3px solid #e67e22;}
.card.hot .star{display:inline;}
.section-title{font-size:12px;color:#8b93a1;margin:2px 0 6px;}
@media (max-width:420px){body{padding:10px 8px 20px;} .card{padding:9px 10px;} .nm{font-size:14px;} .chg{font-size:16px;}}
#tblwrap{display:none;}
@media (min-width:641px){
 body{background:#f4f6f7;color:#2c3e50;padding:16px 20px;}
 .wrap{max-width:1560px;}
 h1{color:#2c3e50;font-size:18px;margin:4px 0 10px;}
 h1 small{color:#7f8c8d;}
 .tab{background:#fff;border:1px solid #cfd8dc;color:#34495e;}
 .tab.on{background:#1a5276;border-color:#1a5276;color:#fff;}
 .mktbar{background:#fff;border:1px solid #e5e8e8;border-radius:8px;color:#2c3e50;box-shadow:0 1px 4px rgba(0,0,0,.08);padding:10px 12px;}
 .mkrow+.mkrow{border-top:1px dashed #e5e8e8;padding-top:6px;margin-top:6px;}
 .mktag{color:#1a5276;background:#eaf2f8;}
 .mkk{background:#f4f6f7;color:#2c3e50;}
 .cond{color:#7f8c8d;font-size:12px;margin:0 0 8px;}
 .fbar{gap:8px;margin:0 0 8px;}
 .fbtn{background:#fff;border:1px solid #cfd8dc;border-radius:16px;color:#34495e;padding:5px 12px;font-size:12px;}
 .fbtn.on{background:#1a5276;border-color:#1a5276;color:#fff;}
 #cards{display:none;}
 #tblwrap{display:block;overflow-x:auto;background:#fff;border-radius:8px;box-shadow:0 1px 4px rgba(0,0,0,.08);}
 table{border-collapse:collapse;width:100%;font-size:12.5px;font-variant-numeric:tabular-nums;}
 th{background:#2c3e50;color:#fff;padding:6px 8px;text-align:left;white-space:nowrap;font-weight:500;}
 td{padding:4px 8px;border-bottom:1px solid #eef1f2;white-space:nowrap;vertical-align:top;color:#2c3e50;}
 tbody tr:hover{background:#f8fbfd;}
 td.nm2{font-weight:600;}
 .ktd .kv,.ktd .kci{display:flex;justify-content:center;align-items:baseline;gap:2px;line-height:1.4;}
 td.ktd{text-align:center;}
 td.mftd{text-align:right;}
 th,td{font-variant-numeric:tabular-nums;}
 .mftd .mf s{color:#7f8c8d;}
 .mftd .mf.pos b{color:#c0392b;}.mftd .mf.neg b{color:#1e8449;}.mftd .mf.flat b{color:#7f8c8d;}
 .ktd em{font-style:normal;font-size:11.5px;}
 .kci{font-size:11px;color:#7f8c8d;line-height:1.3;margin-top:1px;}
 @keyframes tblblink{0%,100%{background:#fff8e1;}50%{background:#ffe082;}}
 tr.hotrow{animation:tblblink 1.1s infinite;}
 tr.hotrow td{border-bottom-color:#ffe082;}
 tr.hotrow td:first-child{border-left:3px solid #e67e22;}
}
.opb{display:flex;flex-wrap:wrap;gap:4px 6px;align-items:center;margin-top:7px;padding-top:6px;border-top:1px dashed #2a2e37;}
.opb .cf{font-size:11px;border:1px solid #2a2e37;border-radius:4px;padding:1px 6px;color:#7f8a99;white-space:nowrap;background:rgba(255,255,255,.02);}
.opb .cf.on{color:#7ee0a2;border-color:#2a5a3a;background:rgba(46,204,113,.12);font-weight:700;}
.opb .cf.mut{color:#8fb8de;border-color:#2a3f5a;}
.opb .opt{flex:1 0 100%;font-size:12px;line-height:1.55;color:#e6eaf0;background:#20242e;border-left:2px solid #3d4b66;padding:3px 8px;border-radius:3px;}
.opb .opt.ok{color:#9be3b4;border-left-color:#2ecc71;}
.opb .opt.w1{color:#f0d98a;border-left-color:#e0b040;}
.opb .opt.w2{color:#9fc9f2;border-left-color:#4a8fd0;}
.opb .opt.w0{color:#b3bcc9;}
.opb .opt.no{color:#8b93a1;}
.dimline{font-size:11px;color:#8fb8de;margin-top:3px;line-height:1.45;}
@media (min-width:641px){
 td.opc{white-space:normal;min-width:150px;}
 td.opc .cf{display:inline-block;font-size:11px;border:1px solid #d5dde3;border-radius:3px;padding:0 4px;margin-right:3px;color:#7f8c8d;background:#f7f9fa;}
 td.opc .cf.on{color:#1e8449;border-color:#a9d9bd;background:#eaf7ef;font-weight:700;}
 td.opc .opt{font-size:11.5px;line-height:1.4;margin-top:2px;color:#34495e;}
 td.opc .opt.ok{color:#1e8449;font-weight:600;}
 td.opc .opt.w1{color:#8a6d1a;font-weight:600;}
 td.opc .opt.w2{color:#1a5276;font-weight:600;}
 td.opc .opt.w0,td.opc .opt.no{color:#7f8c8d;}
 .dimline{color:#7a8b99;}
}
</style></head><body>
<div class="wrap">
<div class="tabs"><a class="tab" href="index.html">日K启动/到位</a><a class="tab on" href="dietou.html">跌透</a></div>
<h1>跌透 · 超跌卖压衰竭 <small>数据截止 __LAST__（__WK__） <span id="liveTag" style="font-weight:700;"></span> <span id="liveStamp" style="color:#7f8c8d;font-size:11px;"></span></small></h1>
<div class="mktbar" id="mktbar">
<div class="mkrow">
<span class="mktag">大盘实时</span>
<span id="mktIdx">上证 --</span>
<span id="mktFlow">主力净流入 --</span>
<svg id="mktSpark" viewBox="0 0 160 30" width="160" height="30" aria-hidden="true"></svg>
<span id="mktStamp" style="margin-left:auto;color:#95a5a6;font-size:11px;">--</span>
</div>
<div class="mkrow">
<span class="mkk" id="mkK240">日K --</span>
<span class="mkk" id="mkK60">60分 --</span>
<span class="mkk" id="mkK30">30分 --</span>
<span class="mkk" id="mkK15">15分 --</span>
<span class="mkk" id="mkK5">5分 --</span>
</div>
</div>
<p class="cond">跌透规则：① 今日收盘创 20 日新低（较前20日最低收盘跌破1%）；② 六维打分 ≥4/6 —— 缩量 / 跌在减 / CCI背离 / K拐头 / 有承接 / 跌幅温和；③ 流通市值 40~200亿、00/60开头、ST除外 ｜ <b>不卡换手率</b>（跌透=缩量，换手自然只有1%上下；换手3%~10%要等放量启动后才满足） ｜ 今日 <b>__N__</b> 只（5分 __N5S__ 只）</p>
<div class="fbar" id="fbar">
<button class="fbtn on" id="b-all" data-f="all" onclick="fset('all',this)">跌透 __N__ 只</button>
<button class="fbtn" id="b-d30" data-f="d30" onclick="fset('d30',this)">30分到位 __N30__ 只</button>
<button class="fbtn" id="b-d60" data-f="d60" onclick="fset('d60',this)">60分到位 __N60__ 只</button>
<button class="fbtn" id="b-d15" data-f="d15" onclick="fset('d15',this)">15分到位 __N15__ 只</button>
<button class="fbtn" id="b-d5" data-f="d5" onclick="fset('d5',this)">5分到位 __N5__ 只</button>
<button class="fbtn" id="b-x30" data-f="x30" onclick="fset('x30',this)">30分K金叉 __NX30__ 只</button>
</div>
<p class="cond" id="legend">确认①＝30分K金叉 或 60分K&gt;D且K回升；确认②＝当日涨幅≥3% 且 收盘位置≥0.7（位置=(收-低)/(高-低)）。到位后按「今日操作」文字做：双确认→尾盘可轻仓试（止损今低，次日10:30前了结）；只①→等尾盘②；只②→明早9:35后等30分金叉；都没有→先观察。</p>
<div id="cards">__EMPTY__</div>
<div id="tblwrap"><table id="tk">
<thead><tr><th>代码</th><th>名称</th><th>分类 / 评分 / 新低</th><th>确认 / 今日操作</th><th style="text-align:center;">周K</th><th style="text-align:center;">日K</th><th style="text-align:center;">120分K</th><th style="text-align:center;">60分K</th><th style="text-align:center;">30分K</th><th style="text-align:center;">15分K</th><th style="text-align:center;">5分K</th><th style="text-align:right;">今日涨幅%</th><th style="text-align:right;">位置</th><th style="text-align:right;">主力净流入</th><th style="text-align:right;">换手%</th><th style="text-align:right;">量比</th><th style="text-align:right;">市值(亿)</th><th style="text-align:right;">昨日最低价</th><th style="text-align:right;">今日最低价</th><th style="text-align:right;">收盘</th></tr></thead>
<tbody></tbody></table></div>
</div>
__SCRIPT__
</body></html>"""


def build_scan():
    df = pd.read_csv(CSV)
    # 叠加盘中实时半根K线(仅本次渲染, 不回写历史CSV)
    _intraday = False
    _live_p = os.path.join(STK, 'today_live.csv')
    if os.path.exists(_live_p):
        try:
            _live = pd.read_csv(_live_p)
            _live = _live[_live['date'] > df['date'].max()]
            if len(_live):
                df = pd.concat([df, _live], ignore_index=True)
                _intraday = True
                print('已叠加盘中实时数据 %d 条 (截至 %s) —— 盘中只刷数据, 不改池' % (len(_live), _live['date'].max()), flush=True)
        except Exception:
            pass
    df = df.sort_values(['code', 'date']).reset_index(drop=True)
    g = df.groupby('code', sort=False)
    df['prev_close'] = g['close'].shift(1)
    df['chg'] = df['close'] / df['prev_close'] - 1
    low9 = g['low'].transform(lambda s: s.rolling(9, min_periods=1).min())
    high9 = g['high'].transform(lambda s: s.rolling(9, min_periods=1).max())
    rsv = ((df['close'] - low9) / (high9 - low9).replace(0, np.nan) * 100).fillna(50)
    df['K'] = rsv.groupby(df['code'], sort=False).transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
    df['D'] = df.groupby(df['code'], sort=False)['K'].transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
    df['K_prev'] = df.groupby('code', sort=False)['K'].shift(1)
    df['D_prev'] = df.groupby('code', sort=False)['D'].shift(1)
    df['prev_low'] = g['low'].shift(1)
    df['vol_ma5'] = g['volume'].transform(lambda s: s.shift(1).rolling(5, min_periods=3).mean())
    df['vrat'] = df['volume'] / df['vol_ma5']
    _uni = pd.read_csv(os.path.join(STK, 'universe.csv'))
    df['turn'] = df['code'].map(_uni.set_index('code')['float_shares_yi'])
    df['turn_pct'] = df['volume'] / (df['turn'] * 1e4)
    df['mcap'] = df['turn'] * df['close']
    df = df.merge(_uni[['code', 'name']], on='code', how='left')

    # 周K（W-FRI聚合）: 周K刚到位/刚启动
    _dw = df[['code', 'date', 'high', 'low', 'close']].copy()
    _dw['_wk'] = pd.to_datetime(_dw['date']).dt.to_period('W-FRI')
    wdf = _dw.groupby(['code', '_wk'], sort=True).agg(high=('high', 'max'), low=('low', 'min'), close=('close', 'last')).reset_index()
    wdf = wdf.sort_values(['code', '_wk']).reset_index(drop=True)
    wg = wdf.groupby('code', sort=False)
    wln = wg['low'].transform(lambda s: s.rolling(9, min_periods=1).min())
    whn = wg['high'].transform(lambda s: s.rolling(9, min_periods=1).max())
    wrsv = ((wdf['close'] - wln) / (whn - wln).replace(0, np.nan) * 100).fillna(50)
    wdf['wK'] = wrsv.groupby(wdf['code']).transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
    wdf['wD'] = wdf.groupby('code')['wK'].transform(lambda s: s.ewm(alpha=1/3, adjust=False).mean())
    wdf['wKp'] = wdf.groupby('code')['wK'].shift(1)
    wdf['wDp'] = wdf.groupby('code')['wD'].shift(1)
    _wl = wdf.groupby('code').tail(1).set_index('code')

    last = df['date'].max()
    cur = df[df['date'] == last].copy()
    cur['周K'] = cur['code'].map(_wl['wK']); cur['周K_D'] = cur['code'].map(_wl['wD'])
    cur['周K_prev'] = cur['code'].map(_wl['wKp']); cur['周K_Dprev'] = cur['code'].map(_wl['wDp'])
    cond_arr = (cur['K_prev'] > 20) & (cur['K'] <= 20)
    cond_st = (cur['K'] <= 20) & (cur['K'] > cur['K_prev'])
    w_arr = (cur['周K_prev'] > 20) & (cur['周K'] <= 20)
    w_st = (cur['周K'] <= 20) & (cur['周K'] > cur['周K_prev'])
    day_ok = cond_arr | cond_st
    wk_ok = w_arr | w_st
    turn_ok = (cur['turn_pct'] >= 3) & (cur['turn_pct'] <= 10)
    cap_ok = (cur['mcap'] >= 40) & (cur['mcap'] <= 200)
    bottom_ok = day_ok & wk_ok
    # 上涨阶段分支：周K、日K都在D上方（多头）且 日K≤65
    up_ok = (cur['周K'] > cur['周K_D']) & (cur['K'] > cur['D']) & (cur['K'] <= 65)
    allok = (bottom_ok | up_ok) & turn_ok & cap_ok
    sel = cur[allok].copy()
    sel['分类'] = np.where(bottom_ok[allok] & cond_st[allok], '刚启动',
                   np.where(bottom_ok[allok], '刚到位', '上涨'))
    sel['周K分类'] = np.where(bottom_ok[allok] & w_st[allok], '周K启动',
                    np.where(bottom_ok[allok], '周K到位', '周K上涨'))
    print('选股(日K+周K+换手3~10%%+市值40~200亿): 底部%d + 上涨分支%d → 去重后%d | 刚启动%d 刚到位%d 上涨%d' % (
        int((bottom_ok & turn_ok & cap_ok).sum()), int((up_ok & turn_ok & cap_ok & ~bottom_ok).sum()), len(sel),
        int((sel['分类']=='刚启动').sum()), int((sel['分类']=='刚到位').sum()), int((sel['分类']=='上涨').sum())), flush=True)

    # ===== 持久池(2026-12-28): 日K>65 或 日K朝下走 → 剔除换新票; 今日入选不在池 → 补充 =====
    POOL_COLS = ['代码', '名称', '加入日期', '分类', '周K分类', '状态', '剔除日期', '剔除原因']
    if os.path.exists(POOL):
        pool = pd.read_csv(POOL, encoding='utf-8-sig', dtype=str).fillna('')
    else:
        pool = pd.DataFrame(columns=POOL_COLS)
    _cm = cur.set_index('code')
    _removed_today, _rem_msg = set(), []
    for _idx in ([] if _intraday else pool.index[pool['状态'] == '在池']):
        _c = pool.at[_idx, '代码']
        if _c not in _cm.index:
            continue
        if pool.at[_idx, '加入日期'] == last:
            continue  # 当日刚入池不评估剔除(避免同一数据重复跑就把新票踢掉)
        _K = _cm.at[_c, 'K']; _Kp = _cm.at[_c, 'K_prev']; _D = _cm.at[_c, 'D']
        _rs = ''
        # 只对已进入上升段(日K>D)的票做止盈/走弱剔除; K≤D 是筑底段不动
        if pd.notna(_K) and pd.notna(_D) and float(_K) > float(_D):
            if float(_K) > 65:
                _rs = '日K>65'
            elif pd.notna(_Kp) and float(_K) < float(_Kp) - 0.05:
                _rs = '日K朝下走'
        if _rs:
            pool.at[_idx, '状态'] = '已剔除'
            pool.at[_idx, '剔除日期'] = last
            pool.at[_idx, '剔除原因'] = _rs
            _removed_today.add(_c)
            _rem_msg.append('%s(%s)' % (pool.at[_idx, '名称'], _rs))
    _act = set(pool.loc[pool['状态'] == '在池', '代码'])
    _added = []
    for _, _r in (sel.iloc[0:0].iterrows() if _intraday else sel.iterrows()):
        _c = _r['code']
        if _c in _act or _c in _removed_today:
            continue
        pool = pd.concat([pool, pd.DataFrame([{
            '代码': _c, '名称': _r.get('name', ''), '加入日期': last,
            '分类': _r['分类'], '周K分类': _r['周K分类'], '状态': '在池',
            '剔除日期': '', '剔除原因': ''}])], ignore_index=True)
        _act.add(_c); _added.append(str(_r.get('name', _c)))
    pool.to_csv(POOL, index=False, encoding='utf-8-sig')
    POOL_STAT['n'] = len(_act); POOL_STAT['added'] = len(_added); POOL_STAT['removed'] = len(_rem_msg)
    POOL_STAT['added_txt'] = '、'.join(_added[:20]); POOL_STAT['rem_txt'] = '、'.join(_rem_msg[:20])
    print('持久池: 在池%d | 今新增%d(%s) | 今剔除%d(%s)' % (len(_act), len(_added), '、'.join(_added[:15]), len(_rem_msg), '、'.join(_rem_msg[:15])), flush=True)
    # 展示集 = 在池票(按今日数据重算分类)
    sel = cur[cur['code'].isin(_act)].copy()
    c_arr = (sel['K_prev'] > 20) & (sel['K'] <= 20)
    c_st = (sel['K'] <= 20) & (sel['K'] > sel['K_prev'])
    w_arr2 = (sel['周K_prev'] > 20) & (sel['周K'] <= 20)
    w_st2 = (sel['周K'] <= 20) & (sel['周K'] > sel['周K_prev'])
    bot2 = (c_arr | c_st) & (w_arr2 | w_st2)
    up2 = (sel['周K'] > sel['周K_D']) & (sel['K'] > sel['D']) & (sel['K'] <= 65)
    sel['分类'] = np.select([bot2 & c_st, bot2, up2 & ~bot2], ['刚启动', '刚到位', '上涨'], default='持有')
    sel['周K分类'] = np.select([bot2 & w_st2, bot2, up2 & ~bot2], ['周K启动', '周K到位', '周K上涨'], default='周K—')

    import concurrent.futures as _cf
    kinds = [('120分K', 'm120'), ('60分K', 'm60'), ('30分K', 'm30'), ('15分K', 'm15'), ('5分K', 'm5')]
    upto = str(last).replace('-', '')
    cdir = os.path.join(STK, 'min_cache')
    res = {}
    def _job(c):
        return c, {nm: _minute_kd_cci(c, kd, upto, cdir) for nm, kd in kinds}
    print('抓取分钟K/CCI (并集%d只, 线程10)...' % len(sel), flush=True)
    with _cf.ThreadPoolExecutor(max_workers=10) as ex:
        for c, rr in ex.map(_job, sel['code'].tolist()):
            res[c] = rr

    for nm, _ in kinds:
        sel[nm] = [res[c][nm][0] if res[c][nm] else np.nan for c in sel['code']]
        sel[nm + '_D'] = [res[c][nm][1] if res[c][nm] else np.nan for c in sel['code']]
        sel[nm + '_prev'] = [res[c][nm][2] if res[c][nm] else np.nan for c in sel['code']]
        sel[nm + '_Dprev'] = [res[c][nm][3] if res[c][nm] else np.nan for c in sel['code']]
        cc = nm[:-1] + 'CCI'
        sel[cc] = [res[c][nm][4] if res[c][nm] else np.nan for c in sel['code']]
        sel[cc + '_prev'] = [res[c][nm][5] if res[c][nm] else np.nan for c in sel['code']]

    # 日CCI
    _sel = set(sel['code'])
    sub = df[df['code'].isin(_sel)].copy()
    sub['tp'] = (sub['high'] + sub['low'] + sub['close']) / 3
    gg = sub.groupby('code', sort=False)
    sub['ma14'] = gg['tp'].transform(lambda s: s.rolling(14, min_periods=14).mean())
    sub['md14'] = gg['tp'].transform(lambda s: s.rolling(14, min_periods=14).apply(lambda x: float(np.abs(x - x.mean()).mean()), raw=True))
    sub['CCI'] = (sub['tp'] - sub['ma14']) / (0.015 * sub['md14'].replace(0, np.nan))
    sub['CCI_prev'] = sub.groupby('code', sort=False)['CCI'].shift(1)
    _cl = sub[sub['date'] == last].set_index('code')
    sel['日CCI'] = sel['code'].map(_cl['CCI'])
    sel['日CCI_prev'] = sel['code'].map(_cl['CCI_prev'])

    out = pd.DataFrame({
        '日期': sel['date'],
        '代码': sel['code'],
        '名称': sel['name'],
        '分类': sel['分类'],
        '周K分类': sel['周K分类'],
        '周K': sel['周K'].round(1), '周K_D': sel['周K_D'].round(1),
        '周K_prev': sel['周K_prev'].round(1), '周K_Dprev': sel['周K_Dprev'].round(1),
        '日K': sel['K'].round(1), '日K_D': sel['D'].round(1),
        '日K_prev': sel['K_prev'].round(1), '日K_Dprev': sel['D_prev'].round(1),
        '日CCI': sel['日CCI'].round(1), '日CCI_prev': sel['日CCI_prev'].round(1),
        '今日涨幅%': (sel['chg'] * 100).round(1),
        '换手%': sel['turn_pct'].round(2),
        '量比': sel['vrat'].round(2),
        '市值(亿)': sel['mcap'].round(1),
        '昨日最低价': sel['prev_low'].round(2),
        '今日最低价': sel['low'].round(2),
        '收盘': sel['close'].round(2),
    })
    for nm, _ in kinds:
        cc = nm[:-1] + 'CCI'
        out[nm] = sel[nm].round(1); out[nm + '_D'] = sel[nm + '_D'].round(1)
        out[nm + '_prev'] = sel[nm + '_prev'].round(1); out[nm + '_Dprev'] = sel[nm + '_Dprev'].round(1)
        out[cc] = sel[cc].round(1); out[cc + '_prev'] = sel[cc + '_prev'].round(1)
    out['_o'] = (out['分类'] != '刚启动').astype(int)
    out = out.sort_values(['_o', '今日涨幅%']).drop(columns='_o').reset_index(drop=True)
    # 当日主力资金(东财 fflow daykline, 与数据日期对齐)
    _mf = _main_flow_batch(out['代码'].tolist(), str(last))
    out['主力净流入'] = [float(_mf.get(c, (np.nan, np.nan, ''))[0]) for c in out['代码']]
    out['主力净占比'] = [float(_mf.get(c, (np.nan, np.nan, ''))[1]) for c in out['代码']]
    print('当日主力资金: %d/%d 拿到' % (int(out['主力净流入'].notna().sum()), len(out)), flush=True)
    # ===== 前端实时刷新数据包: 日线/分钟 序列(最后70根 [高,低,收]) =====
    global SDATA
    _dser = {}
    _dsub = df[df['code'].isin(set(out['代码']))].sort_values(['code', 'date'])
    for _c, _g in _dsub.groupby('code', sort=False):
        _g = _g.tail(70)
        _dser[_c] = [[round(float(_h), 3), round(float(_l), 3), round(float(_cl), 3)]
                     for _h, _l, _cl in zip(_g['high'], _g['low'], _g['close'])]
    _cdir = os.path.join(STK, 'min_cache')
    _sd = []
    for _, _r in out.iterrows():
        _c = _r['代码']
        _item = {
            'code': _c, 'name': str(_r['名称']), 'cat': str(_r['分类']),
            'wcat': str(_r.get('周K分类', '') if pd.notna(_r.get('周K分类', '')) else ''),
            'chg': float(_r['今日涨幅%']), 'turn': float(_r['换手%']), 'vr': float(_r['量比']),
            'mcap': float(_r['市值(亿)']), 'plow': float(_r['昨日最低价']),
            'low': float(_r['今日最低价']), 'close': float(_r['收盘']),
            'wk': [float(_r['周K']) if pd.notna(_r['周K']) else None,
                   float(_r['周K_D']) if pd.notna(_r['周K_D']) else None,
                   float(_r['周K_prev']) if pd.notna(_r['周K_prev']) else None,
                   float(_r['周K_Dprev']) if pd.notna(_r['周K_Dprev']) else None],
            'mf': [None if pd.isna(_r['主力净流入']) else float(_r['主力净流入']),
                   None if pd.isna(_r['主力净占比']) else float(_r['主力净占比'])],
            'd': _dser.get(_c, []),
        }
        for _nm, _kd in kinds:
            try:
                _bars = _minute_bars(_c, _kd, upto, _cdir) or []
                _bars = _bars[-70:]
                _item[_kd] = [[round(float(b[3]), 3), round(float(b[4]), 3), round(float(b[2]), 3)] for b in _bars]
            except Exception:
                _item[_kd] = []
        _sd.append(_item)
    SDATA = _sd
    try:
        json.dump(_sd, open(os.path.join(STK, 'sdata.json'), 'w'), ensure_ascii=False)
    except Exception:
        pass
    out.to_csv(os.path.join(STK, 'watchlist_tracker.csv'), index=False, encoding='utf-8-sig')
    print('输出 %d 行' % len(out), flush=True)
    global DOUT, SDATA_D, LASTDATE
    LASTDATE = str(last)
    try:
        DOUT, SDATA_D = build_dietou(df, last, _uni)
    except Exception as _e:
        import traceback
        traceback.print_exc()
        DOUT, SDATA_D = pd.DataFrame(), []
    return out


JS_CORE = '/* ==== 大盘实时: 上证指数 / 主力净流入 / 日K·60·30·15·5分 KDJ ==== */\nvar mktTimer=null;\nfunction mktInSession(){var d=new Date(),w=d.getDay();if(w===0||w===6)return false;var m=d.getHours()*100+d.getMinutes();return (m>=925&&m<=1132)||(m>=1258&&m<=1502);}\nfunction mktScript(url){\n  return new Promise(function(res){\n    var s=document.createElement(\'script\'); s.src=url; var d=false;\n    s.onload=s.onerror=function(){ if(d)return; d=true; try{s.remove();}catch(e){} res(); };\n    document.head.appendChild(s);\n  });\n}\nfunction mktQuote(){\n  return mktScript(\'https://qt.gtimg.cn/q=sh000001&_=\'+Date.now()).then(function(){\n    var s=window[\'v_sh000001\']; if(!s) return;\n    var p=s.split(\'~\'); if(p.length<35) return;\n    var price=parseFloat(p[3]), pct=parseFloat(p[32]), amt=parseFloat(p[37])/1e4;\n    var c=pct>0.001?\'#f05a5a\':(pct<-0.001?\'#2ecc71\':\'#8b93a1\'), sg=pct>0.001?\'+\':\'\';\n    document.getElementById(\'mktIdx\').innerHTML=\'<b style="font-size:15px;color:\'+c+\';">上证 \'+price.toFixed(2)+\'</b> <b style="color:\'+c+\';">\'+sg+pct.toFixed(2)+\'%</b> <span style="color:#8b93a1;font-size:11px;">高\'+p[33]+\' 低\'+p[34]+(isFinite(amt)?\' 额\'+amt.toFixed(0)+\'亿\':\'\')+\'</span>\';\n  });\n}\nfunction mktFlow(){\n  window.mktFlowCb=function(j){\n    try{\n      var d=j.data.diff[0], v=(+d.f62)/1e8, p=+d.f184;\n      var c=v>0?\'#f05a5a\':(v<0?\'#2ecc71\':\'#8b93a1\');\n      document.getElementById(\'mktFlow\').innerHTML=\'主力净流入 <b style="color:\'+c+\';">\'+(v>0?\'+\':\'\')+v.toFixed(1)+\'亿</b> <span style="font-size:11px;color:#8b93a1;">(\'+(p>0?\'+\':\'\')+p.toFixed(2)+\'%)</span>\';\n    }catch(e){}\n  };\n  return mktScript(\'https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2&secids=1.000001&fields=f2,f3,f62,f184&cb=mktFlowCb&_=\'+Date.now());\n}\nfunction mktKdjCalc(rows){\n  var K=50,D=50,arr=[];\n  for(var i=0;i<rows.length;i++){\n    var s=Math.max(0,i-8), hn=-1e9, ln=1e9, j;\n    for(j=s;j<=i;j++){ var h=+rows[j].high, l=+rows[j].low; if(h>hn)hn=h; if(l<ln)ln=l; }\n    var rsv = hn===ln ? 50 : (+rows[i].close-ln)/(hn-ln)*100;\n    K=K*2/3+rsv/3; D=D*2/3+K/3;\n    arr.push({k:K,d:D});\n  }\n  return arr;\n}\nfunction mktKdjTxt(a){\n  if(!a||a.length<2) return \'--\';\n  var x=a[a.length-1], y=a[a.length-2];\n  var tag=x.k<=20?\' 低位\':(x.k>=80?\' 高位\':\'\');\n  var dir=x.k>y.k+0.05?\'↑\':(x.k<y.k-0.05?\'↓\':\'→\');\n  var cr=(y.k<=y.d&&x.k>x.d)?\' 金叉\':((y.k>=y.d&&x.k<x.d)?\' 死叉\':\'\');\n  var c=x.k>x.d?\'#f05a5a\':\'#2ecc71\';\n  return \'<span style="color:#8b93a1;">K</span> <b style="color:\'+c+\';">\'+x.k.toFixed(1)+\'</b> <span style="color:#8b93a1;">D</span> \'+x.d.toFixed(1)+\' \'+dir+tag+cr;\n}\nfunction mktKdjOne(sc){\n  var nm=\'__mk\'+sc;\n  var url=\'https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20\'+nm+\'=/CN_MarketDataService.getKLineData?symbol=sh000001&scale=\'+sc+\'&ma=no&datalen=120&_=\'+Date.now();\n  return mktScript(url).then(function(){\n    var rows=window[nm];\n    if(!rows||!rows.length) return;\n    var a=mktKdjCalc(rows), el=document.getElementById(\'mkK\'+sc);\n    if(el) el.innerHTML=(sc==240?\'日K \':sc+\'分 \')+mktKdjTxt(a);\n    if(sc===5) mktSpark(rows);\n  });\n}\nfunction mktSpark(rows){\n  try{\n    var day=rows[rows.length-1].day.slice(0,10), pts=[], i;\n    for(i=0;i<rows.length;i++) if(rows[i].day.slice(0,10)===day) pts.push(+rows[i].close);\n    if(pts.length<2) return;\n    var mn=Math.min.apply(null,pts), mx=Math.max.apply(null,pts), rng=(mx-mn)||1, xy=[];\n    for(i=0;i<pts.length;i++){ var x=i/(pts.length-1)*160, y=28-(pts[i]-mn)/rng*24; xy.push(x.toFixed(1)+\',\'+y.toFixed(1)); }\n    var col=pts[pts.length-1]>=pts[0]?\'#f05a5a\':\'#2ecc71\';\n    document.getElementById(\'mktSpark\').innerHTML=\'<polyline fill="none" stroke="\'+col+\'" stroke-width="1.5" points="\'+xy.join(\' \')+\'"/>\';\n  }catch(e){}\n}\nfunction mktRefresh(){\n  try{ mktQuote(); mktFlow(); [240,60,30,15,5].forEach(function(sc){ mktKdjOne(sc); }); }catch(e){}\n  var d=new Date(), pad=function(n){ return (\'0\'+n).slice(-2); };\n  var st=document.getElementById(\'mktStamp\'); if(st) st.textContent=\'更新 \'+pad(d.getHours())+\':\'+pad(d.getMinutes())+\':\'+pad(d.getSeconds());\n  clearTimeout(mktTimer);\n  mktTimer=setTimeout(mktRefresh, mktInSession()?20000:120000);\n}\nsetTimeout(mktRefresh, 300);\n\n/* ==== 个股盘中实时: 腾讯快照(15s) + 新浪分钟K(60s) + 东财主力资金(60s) → 重算 K/D/CCI → 重渲染 ==== */\nvar RED=\'#f05a5a\', GRN=\'#2ecc71\', GOLD=\'#f1c40f\', GRY=\'#8b93a1\', DIM=\'#cfd6e0\';\nvar TRED=\'#c0392b\', TGRN=\'#1e8449\', TGOLD=\'#b8860b\';\nvar SD = (window.SD||[]).slice();\nvar SLAST = window.SLAST||\'\';\nvar SDBASE = {};\nSD.forEach(function(s){\n  SDBASE[s.code] = {d:(s.d||[]).slice(), m120:(s.m120||[]).slice(), m60:(s.m60||[]).slice(), m30:(s.m30||[]).slice(),\n                    m15:(s.m15||[]).slice(), m5:(s.m5||[]).slice(), plow:s.plow};\n});\nfunction kdjCalc(bars){\n  var K=null,D=null,out=[];\n  for(var i=0;i<bars.length;i++){\n    var s=Math.max(0,i-8), hn=-1e18, ln=1e18;\n    for(var j=s;j<=i;j++){ if(bars[j][0]>hn)hn=bars[j][0]; if(bars[j][1]<ln)ln=bars[j][1]; }\n    var rsv = hn===ln ? 50 : (bars[i][2]-ln)/(hn-ln)*100;\n    if(K===null){ K=rsv; D=rsv; } else { K=K*2/3+rsv/3; D=D*2/3+K/3; }\n    out.push([K,D]);\n  }\n  return out;\n}\nfunction cciCalc(bars){\n  var tp=[],i,k;\n  for(i=0;i<bars.length;i++) tp.push((bars[i][0]+bars[i][1]+bars[i][2])/3);\n  var out=[], n=tp.length;\n  for(i=0;i<n;i++){\n    if(i<13){ out.push(NaN); continue; }\n    var sum=0;\n    for(k=i-13;k<=i;k++) sum+=tp[k];\n    var ma=sum/14, md=0;\n    for(k=i-13;k<=i;k++) md+=Math.abs(tp[k]-ma);\n    md/=14;\n    out.push(md===0?NaN:(tp[i]-ma)/(0.015*md));\n  }\n  return out;\n}\nfunction calcOne(bars){\n  if(!bars || bars.length<3) return {K:NaN,D:NaN,Kp:NaN,Dp:NaN,cci:NaN,ccip:NaN};\n  var kd=kdjCalc(bars), cc=cciCalc(bars), m=kd.length;\n  return {K:kd[m-1][0], D:kd[m-1][1], Kp:kd[m-2][0], Dp:kd[m-2][1], cci:cc[m-1], ccip:cc[m-2]};\n}\nfunction calcStock(s){\n  s.v = {d:calcOne(s.d), m120:calcOne(s.m120), m60:calcOne(s.m60), m30:calcOne(s.m30), m15:calcOne(s.m15), m5:calcOne(s.m5)};\n}\nfunction dirOf(v,pv){\n  if(v===null||v===undefined||pv===null||pv===undefined||isNaN(v)||isNaN(pv)) return [\'\',GRY];\n  if(v>pv+0.05) return [\'↑\',RED];\n  if(v<pv-0.05) return [\'↓\',GRN];\n  return [\'→\',GRY];\n}\nfunction crossOf(K,D,Kp,Dp){\n  if(isNaN(K)||isNaN(D)||isNaN(Kp)||isNaN(Dp)) return \'\';\n  if(Kp<=Dp && K>D) return \'金叉\';\n  if(Kp>=Dp && K<D) return \'死叉\';\n  return \'\';\n}\nfunction chipHtml(label,v){\n  if(!v || isNaN(v.K)) return \'<span class="mk"><i>\'+label+\'</i> —</span>\';\n  var K=v.K, done=K<=20, a=dirOf(K,v.Kp), cr=crossOf(K,v.D,v.Kp,v.Dp);\n  var s=\'<span class="mk\'+(done?\' done\':\'\')+\'"><i>\'+label+\'</i> <b style="color:\'+(done?GOLD:DIM)+\'">\'+K.toFixed(1)+\'</b><s style="color:\'+a[1]+\'">\'+a[0]+\'</s>\';\n  if(cr) s+=\'<em style="color:\'+(cr===\'金叉\'?RED:GRN)+\'"> \'+cr+\'</em>\';\n  else if(done) s+=\'<em style="color:\'+GOLD+\'"> 到位</em>\';\n  return s+\'</span>\';\n}\nfunction hbHtml(tag,v){\n  if(!v || isNaN(v.cci)) return \'<span class="hb"><span class="hb-t">\'+tag+\'</span></span>\';\n  var cf=v.cci, a=dirOf(cf,v.ccip), c=cf>100?RED:(cf<-100?GRN:DIM);\n  return \'<span class="hb"><span class="hb-t">\'+tag+\'</span><span class="hb-c">CCI <b style="color:\'+c+\'">\'+cf.toFixed(0)+\'</b><span style="color:\'+a[1]+\'">\'+a[0]+\'</span></span></span>\';\n}\nfunction tcellHtml(v){\n  if(!v || isNaN(v.K)) return \'<td class="ktd">·</td>\';\n  var K=v.K, done=K<=20, a=dirOf(K,v.Kp), cr=crossOf(K,v.D,v.Kp,v.Dp);\n  var acL = a[0]===\'↑\'?TRED:(a[0]===\'↓\'?TGRN:\'#7f8c8d\');\n  var line=\'<div class="kv"><b style="color:\'+(done?TGOLD:\'#2c3e50\')+\'">\'+K.toFixed(1)+\'</b> <span style="color:\'+acL+\'">\'+a[0]+\'</span>\';\n  if(cr) line+=\' <em style="color:\'+(cr===\'金叉\'?TRED:TGRN)+\'">\'+cr+\'</em>\';\n  else if(done) line+=\' <em style="color:\'+TGOLD+\';font-weight:700;">到位</em>\';\n  line+=\'</div>\';\n  var sub=\'\';\n  if((done||cr===\'金叉\') && !isNaN(v.cci)){\n    var cf=v.cci, a2=dirOf(cf,v.ccip), acL2=a2[0]===\'↑\'?TRED:(a2[0]===\'↓\'?TGRN:\'#7f8c8d\');\n    var cc=cf>100?TRED:(cf<-100?TGRN:\'#34495e\');\n    sub=\'<div class="kci">CCI <b style="color:\'+cc+\'">\'+cf.toFixed(0)+\'</b><span style="color:\'+acL2+\'">\'+a2[0]+\'</span></div>\';\n  }\n  return \'<td class="ktd">\'+line+sub+\'</td>\';\n}\nfunction mfFmt(v){\n  if(v===null||v===undefined||isNaN(v)) return \'—\';\n  var sg=v>0?\'+\':\'\';\n  if(Math.abs(v)>=1e8) return sg+(v/1e8).toFixed(2)+\'亿\';\n  if(Math.abs(v)>=1e4) return sg+(v/1e4).toFixed(0)+\'万\';\n  return sg+v.toFixed(0);\n}\nfunction mfHtml(s){\n  var v=s.mf?s.mf[0]:NaN, p=s.mf?s.mf[1]:NaN;\n  if(v===null||v===undefined||isNaN(v)) return \'<span class="mf flat"><b>—</b></span>\';\n  var cls=v>0?\'pos\':(v<0?\'neg\':\'flat\');\n  var pt=(p!==null&&p!==undefined&&!isNaN(p))?\'<s>\'+(p>0?\'+\':\'\')+p.toFixed(2)+\'%</s>\':\'\';\n  return \'<span class="mf \'+cls+\'" data-code="\'+s.code+\'"><b>\'+mfFmt(v)+\'</b>\'+pt+\'</span>\';\n}\nfunction catBadge(c){\n  if(c&&c.indexOf(\'跌透\')===0) return \'<span class="bd" style="color:#9be3b4;border-color:#2a5a3a;background:rgba(46,204,113,.10)">\'+c+\'</span>\';\n  if(c===\'刚启动\') return \'<span class="bd" style="color:#ff8a8a;border-color:#5a2a2a;background:rgba(240,90,90,.10)">刚启动</span>\';\n  if(c===\'上涨\') return \'<span class="bd" style="color:#e8c15a;border-color:#5a4a1a;background:rgba(241,196,15,.08)">上涨</span>\';\n  if(c===\'持有\') return \'<span class="bd" style="color:#9aa4b2;border-color:#3a4150;background:rgba(255,255,255,.04)">持有</span>\';\n  return \'<span class="bd" style="color:#7fb3e8;border-color:#2a3f5a;background:rgba(127,179,232,.08)">刚到位</span>\';\n}\nfunction setTxt(id, txt){ var el=document.getElementById(id); if(el) el.textContent=txt; }\nvar curFilter=\'all\';\nfunction applyFilter(){\n  var f=curFilter;\n  document.querySelectorAll(\'#cards .card\').forEach(function(c){\n    c.style.display=(f===\'all\'||c.getAttribute(\'data-\'+f)===\'1\')?\'\':\'none\';\n  });\n  document.querySelectorAll(\'#tk tbody tr\').forEach(function(tr){\n    tr.style.display=(f===\'all\'||tr.getAttribute(\'data-\'+f)===\'1\')?\'\':\'none\';\n  });\n}\nfunction fset(f, btn){\n  curFilter=f;\n  document.querySelectorAll(\'.fbtn\').forEach(function(b){ b.classList.toggle(\'on\', b.getAttribute(\'data-f\')===f); });\n  applyFilter();\n}\nfunction posOf(s){ try{ var a=(s.d&&s.d.length)?s.d[s.d.length-1]:null; if(!a) return NaN; var h=+a[0], l=+a[1], c=+a[2]; if(!(h>l)) return 0.5; return (c-l)/(h-l); }catch(e){ return NaN; } }\nfunction opOf(s){\n  var c1=s._c1, c2=s._c2, dw=s._dw;\n  if(dw){\n    if(c1&&c2) return [\'ok\',\'到位+双确认（①分钟拐头 + ②收盘强）→ 尾盘可轻仓试，止损=今日最低，明日10:30前了结\',\'双确认 · 尾盘可试\'];\n    if(c1) return [\'w1\',\'到位 + 只有①分钟确认 → 等尾盘②（涨幅≥3%且收盘位置≥0.7）再动手；没跟上就等明天\',\'只① · 等尾盘②\'];\n    if(c2) return [\'w2\',\'到位 + 只有②日线确认 → 明早9:35后等30分K金叉再进，不金叉不碰\',\'只② · 明早等金叉\'];\n    return [\'w0\',\'只是到位、两条都没出 → 先观察，等30分金叉 或 60分K>D回升\',\'到位 · 观察等拐头\'];\n  }\n  if(window.BALL===\'跌透\') return c1 ? [\'w1\',\'分钟已拐头（①✓）但30/60分K还在20上方 → 不追高，等回落到≤20 或 30分金叉再看\',\'①✓ · 等回落到低位\'] : [\'no\',\'分钟未到位（30/60分K都>20）→ 等30/60分K≤20 或 30分金叉 再盯\',\'未到位 · 等\'];\n  if(s.cat===\'上涨\') return [\'no\',\'上涨分支（趋势票，不按到位做）→ 看日K是否守住D线，破D离场\',\'非到位 · 看D线\'];\n  return [\'no\',\'池内老票（分类未重新到位）→ 等日K拐头或周K到位；日K>65 换票\',\'老票 · 等日K拐头\'];\n}\nfunction opCardHtml(s){\n  var o=opOf(s), p=isNaN(s._pos)?\'—\':s._pos.toFixed(2);\n  return \'<div class="opb">\'\n    +\'<span class="cf \'+(s._c1?\'on\':\'off\')+\'">①分钟确认 \'+(s._c1?\'✓\':\'—\')+\'</span>\'\n    +\'<span class="cf \'+(s._c2?\'on\':\'off\')+\'">②日线确认 \'+(s._c2?\'✓\':\'—\')+\'</span>\'\n    +\'<span class="cf mut">收盘位置 \'+p+\'</span>\'\n    +\'<div class="opt \'+o[0]+\'">\'+o[1]+\'</div></div>\';\n}\nfunction opTdHtml(s){\n  var o=opOf(s);\n  return \'<td class="opc"><span class="cf \'+(s._c1?\'on\':\'off\')+\'">①\'+(s._c1?\'✓\':\'—\')+\'</span>\'\n    +\'<span class="cf \'+(s._c2?\'on\':\'off\')+\'">②\'+(s._c2?\'✓\':\'—\')+\'</span>\'\n    +\'<div class="opt \'+o[0]+\'">\'+o[2]+\'</div></td>\';\n}\nfunction renderAll(){\n  if(!SD.length) return;\n  var arr=SD.slice();\n  arr.forEach(calcStock);\n  arr.forEach(function(s){\n    var v=s.v;\n    s._f30=(!isNaN(v.m30.K)&&v.m30.K<=20)?1:0;\n    s._f60=(!isNaN(v.m60.K)&&v.m60.K<=20)?1:0;\n    s._f120=(!isNaN(v.m120.K)&&v.m120.K<=20)?1:0;\n    s._f15=(!isNaN(v.m15.K)&&v.m15.K<=20)?1:0;\n    s._f5=(!isNaN(v.m5.K)&&v.m5.K<=20)?1:0;\n    s._fx=(crossOf(v.m30.K,v.m30.D,v.m30.Kp,v.m30.Dp)===\'金叉\')?1:0;\n    s._fx60=(crossOf(v.m60.K,v.m60.D,v.m60.Kp,v.m60.Dp)===\'金叉\')?1:0;\n    s._c1=(s._fx||s._fx60||(!isNaN(v.m60.K)&&!isNaN(v.m60.D)&&v.m60.K>v.m60.D&&v.m60.K>v.m60.Kp))?1:0;\n    s._pos=posOf(s);\n    s._c2=((+s.chg)>=3&&s._pos>=0.7)?1:0;\n    s._dw=(window.BALL===\'跌透\')?((s._f30||s._f60||s._fx)?1:0):((s.cat===\'刚启动\'||s.cat===\'刚到位\')?1:0);\n    s._hot=(s._f30||s._fx||(window.DT60&&s._f60))?1:0;\n    s._h1=(s._f30||(window.DT60&&s._f60))?1:0; s._h2=(s._fx&&!s._h1)?1:0;\n    var os={\'刚启动\':0,\'上涨\':1,\'刚到位\':2}[s.cat];\n    if(s.sc!==undefined) os=100-s.sc;\n    s._os=(os===undefined)?2:os;\n  });\n  arr.sort(function(a,b){\n    return (b._h1-a._h1)||(b._h2-a._h2)||(a._os-b._os)||(a.chg-b.chg);\n  });\n  var n30=0,n60=0,n15=0,n5=0,nx30=0;\n  arr.forEach(function(s){ n30+=s._f30; n60+=s._f60; n15+=s._f15; n5+=s._f5; nx30+=s._fx; });\n  setTxt(\'b-all\',(window.BALL||\'池内\')+\' \'+arr.length+\' 只\');\n  setTxt(\'b-d30\',\'★30分到位 \'+n30+\' 只\');\n  setTxt(\'b-d60\',\'60分到位 \'+n60+\' 只\');\n  setTxt(\'b-d15\',\'15分到位 \'+n15+\' 只\');\n  setTxt(\'b-d5\',\'5分到位 \'+n5+\' 只\');\n  setTxt(\'b-x30\',\'30分K金叉 \'+nx30+\' 只\');\n  var ch=[], tr=[];\n  arr.forEach(function(s){\n    var v=s.v, chg=s.chg;\n    var cls=chg>0?\'up\':(chg<0?\'dn\':\'flat\');\n    var chgStr=(chg>0?\'+\':\'\')+chg.toFixed(2)+\'%\';\n    var hbs=\'\';\n    if(s._f30) hbs+=hbHtml(\'★30分到位\',v.m30);\n    else if(s._fx) hbs+=hbHtml(\'★30分金叉\',v.m30);\n    if(s._f60) hbs+=hbHtml(\'★60分到位\',v.m60);\n    if(s._f120) hbs+=hbHtml(\'★120分到位\',v.m120);\n    if(s._f15) hbs+=hbHtml(\'★15分到位\',v.m15);\n    if(s._f5) hbs+=hbHtml(\'★5分到位\',v.m5);\n    var hbsHtml=hbs?(\'<div class="hbs">\'+hbs+\'</div>\'):\'\';\n    var mid=chipHtml(\'日K\',v.d)+chipHtml(\'120分\',v.m120)+chipHtml(\'60分\',v.m60)+chipHtml(\'30分\',v.m30)+chipHtml(\'15分\',v.m15)+chipHtml(\'5分\',v.m5)\n           +\'<span class="mk"><i>换手</i> <b>\'+s.turn.toFixed(2)+\'%</b></span>\';\n    var vr=s.vr;\n    var vtag=vr>=1.5?\' <span class="tagf">放量</span>\':(vr<0.8?\' <span style="color:#8b93a1">缩量</span>\':\'\');\n    var wKs=(s.wk && s.wk[0]!==null && s.wk[0]!==undefined)?(\'<span>周K <b>\'+Number(s.wk[0]).toFixed(1)+\'</b></span>\'):\'\';\n    var bot=\'<span>主力 \'+mfHtml(s)+\'</span>\'\n      +\'<span>量比 <b>\'+vr.toFixed(2)+\'</b>\'+vtag+\'</span>\'\n      +\'<span>市值 <b>\'+s.mcap.toFixed(1)+\'亿</b></span>\'+wKs\n      +\'<span>昨低 <b>\'+s.plow.toFixed(2)+\'</b></span><span>今低 <b>\'+s.low.toFixed(2)+\'</b></span><span>收盘 <b>\'+s.close.toFixed(2)+\'</b></span>\';\n    ch.push(\'<div class="card\'+(s._hot?\' hot\':\'\')+\'" data-d30="\'+s._f30+\'" data-d60="\'+s._f60+\'" data-d15="\'+s._f15+\'" data-d5="\'+s._f5+\'" data-x30="\'+s._fx+\'">\'\n      +\'<div class="top"><span class="star">★</span><span class="nm">\'+s.name+\'</span><span class="cd">\'+s.code.slice(2)+\'</span> \'+catBadge(s.cat)+(s.wcat&&s.cat.indexOf(\'跌透\')===0?\'<span class="cd">\'+s.wcat+\'</span>\':\'\')\n      +\'<span class="chg \'+cls+\'">\'+chgStr+\'</span></div>\'+(s.dim?\'<div class="dimline">六维命中：\'+s.dim+\'</div>\':\'\')+hbsHtml\n      +\'<div class="mid">\'+mid+\'</div><div class="bot">\'+bot+\'</div>\'+opCardHtml(s)+\'</div>\');\n    var catc=s.cat===\'刚启动\'?\'#c0392b\':(s.cat===\'上涨\'?\'#b8860b\':(s.cat===\'刚到位\'?\'#1a5276\':\'#7f8c8d\'));\n    var tchg=chg>0?TRED:(chg<0?TGRN:\'#7f8c8d\');\n    var wkObj=s.wk?{K:s.wk[0],D:s.wk[1],Kp:s.wk[2],Dp:s.wk[3],cci:NaN,ccip:NaN}:null;\n    tr.push(\'<tr\'+(s._hot?\' class="hotrow"\':\'\')+\' data-d30="\'+s._f30+\'" data-d60="\'+s._f60+\'" data-d15="\'+s._f15+\'" data-d5="\'+s._f5+\'" data-x30="\'+s._fx+\'">\'\n      +\'<td>\'+s.code+\'</td><td class="nm2">\'+s.name+\'</td>\'\n      +\'<td><b style="color:\'+catc+\';">\'+s.cat+\'</b> <span style="color:#7f8c8d;font-size:11px;">\'+s.wcat+\'</span>\'+(s.dim?\'<div class="dimline" style="white-space:normal;max-width:210px;">\'+s.dim+\'</div>\':\'\')+\'</td>\'\n      +opTdHtml(s)+tcellHtml(wkObj)+tcellHtml(v.d)+tcellHtml(v.m120)+tcellHtml(v.m60)+tcellHtml(v.m30)+tcellHtml(v.m15)+tcellHtml(v.m5)\n      +\'<td style="color:\'+tchg+\';font-weight:700;text-align:right;">\'+chg.toFixed(2)+\'</td>\'\n      +\'<td style="text-align:right;">\'+(isNaN(s._pos)?\'—\':s._pos.toFixed(2))+\'</td>\'\n      +\'<td class="mftd">\'+mfHtml(s)+\'</td>\'\n      +\'<td style="text-align:right;">\'+s.turn.toFixed(2)+\'</td><td style="text-align:right;">\'+vr.toFixed(2)+\'</td>\'\n      +\'<td style="text-align:right;">\'+s.mcap.toFixed(1)+\'</td><td style="text-align:right;">\'+s.plow.toFixed(2)+\'</td>\'\n      +\'<td style="text-align:right;">\'+s.low.toFixed(2)+\'</td><td style="text-align:right;">\'+s.close.toFixed(2)+\'</td>\'\n      +\'</tr>\');\n  });\n  document.getElementById(\'cards\').innerHTML=ch.join(\'\');\n  document.querySelector(\'#tk tbody\').innerHTML=tr.join(\'\');\n  applyFilter();\n}\n/* ---- 腾讯批量快照: 现价/涨幅/换手/量比/流通市值/最高最低 → 更新日线今日bar ---- */\nfunction parseQt(raw){\n  var p=raw.split(\'~\');\n  if(p.length<50) return null;\n  var price=+p[3], high=+p[33], low=+p[34];\n  if(!(price>0)) return null;\n  return {price:price, prev:+p[4], open:+p[5], high:high, low:low,\n          chg:+p[32], turn:+p[38], vr:+p[49], mcap:+p[44], date:(p[30]||\'\').slice(0,8)};\n}\nfunction qtRefresh(){\n  if(!SD.length) return Promise.resolve();\n  var q=SD.map(function(s){return s.code;}).join(\',\');\n  return mktScript(\'https://qt.gtimg.cn/q=\'+q+\'&_=\'+Date.now()).then(function(){\n    var touched=false;\n    SD.forEach(function(s){\n      var raw=window[\'v_\'+s.code]; if(!raw) return;\n      var d=parseQt(raw); if(!d) return;\n      s.close=d.price; s.chg=d.chg; s.turn=d.turn; s.vr=d.vr; s.mcap=d.mcap; s.low=d.low;\n      var base=SDBASE[s.code]; if(!base||!base.d.length) return;\n      if(d.date && d.date>SLAST){\n        var nb=[d.high, d.low, d.price];\n        if(s._liveDate===d.date && s.d.length>base.d.length) s.d[s.d.length-1]=nb;\n        else { s.d=base.d.concat([nb]); s._liveDate=d.date; }\n        s.plow=base.d[base.d.length-1][1];\n      } else if(d.date===SLAST){\n        s.d=base.d.slice(0,base.d.length-1).concat([[d.high, d.low, d.price]]);\n      }\n      touched=true;\n    });\n    if(touched) renderAll();\n    stampLive();\n  });\n}\nfunction stampLive(){\n  var d=new Date(), p=function(n){ return (\'0\'+n).slice(-2); };\n  var el=document.getElementById(\'liveStamp\');\n  if(el) el.textContent=\'数据更新 \'+p(d.getHours())+\':\'+p(d.getMinutes())+\':\'+p(d.getSeconds());\n}\n/* ---- 腾讯分钟K(CORS fetch, 与构建时同源): 60/30/15/5 分序列 → 重算 ---- */\nvar minBusy=false;\nfunction txMinOne(s, kind, cb){\n  var url=\'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param=\'+s.code+\',\'+kind+\',,,480,&_=\'+Date.now();\n  fetch(url).then(function(r){ return r.json(); }).then(function(j){\n    try{\n      var arr=(j && j.data && j.data[s.code] && j.data[s.code][kind]) || [];\n      var today=new Date(), pad=function(n){return (\'0\'+n).slice(-2);};\n      var todayStr=\'\'+today.getFullYear()+pad(today.getMonth()+1)+pad(today.getDate());\n      var bars=[];\n      for(var i=0;i<arr.length;i++){\n        var b=arr[i];\n        if(!b || b.length<5) continue;\n        if(String(b[0]).slice(0,8) > todayStr) continue;\n        bars.push([+b[3], +b[4], +b[2]]);\n      }\n      if(bars.length) s[kind]=bars;\n    }catch(e){}\n    cb&&cb();\n  }).catch(function(){ cb&&cb(); });\n}\nfunction minRefreshAll(){\n  if(!SD.length||minBusy) return;\n  minBusy=true;\n  var jobs=[];\n  SD.forEach(function(s){ [\'m120\',\'m60\',\'m30\',\'m15\',\'m5\'].forEach(function(k){ jobs.push([s,k]); }); });\n  var idx=0, active=0, doneN=0, total=jobs.length;\n  function pump(){\n    while(active<4 && idx<total){\n      var j=jobs[idx++]; active++;\n      txMinOne(j[0], j[1], function(){\n        active--; doneN++;\n        if(doneN>=total){ minBusy=false; renderAll(); } else pump();\n      });\n    }\n  }\n  pump();\n}\n/* ---- 东财主力资金(JSONP): 当日净流入/占比 ---- */\nvar mfSeq=0;\nfunction mfOne(s, cb){\n  var secid=(s.code.indexOf(\'sh\')===0?\'1.\':\'0.\')+s.code.slice(2);\n  var nm=\'mfCb\'+(++mfSeq);\n  var url=\'https://push2.eastmoney.com/api/qt/stock/fflow/daykline/get?lmt=1&klt=101&secid=\'+secid\n    +\'&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56,f57&ut=fa5fd1943c7b386f172d6893dbfba10b&cb=\'+nm+\'&_=\'+Date.now();\n  mktScript(url).then(function(){\n    var j=window[nm];\n    try{ delete window[nm]; }catch(e){ window[nm]=undefined; }\n    try{\n      var ks=(((j||{}).data||{}).klines)||[];\n      if(ks.length){ var p=ks[ks.length-1].split(\',\'); var amt=parseFloat(p[1]), pct=parseFloat(p[6]); if(isFinite(amt)) s.mf=[amt,pct]; }\n    }catch(e){}\n    cb&&cb();\n  });\n}\nvar mfBusy=false;\nfunction mfRefreshAll(){\n  if(!SD.length||mfBusy) return;\n  mfBusy=true;\n  var idx=0, active=0, doneN=0, total=SD.length;\n  function pump(){\n    while(active<4 && idx<total){\n      var s=SD[idx++]; active++;\n      mfOne(s, function(){\n        active--; doneN++;\n        if(doneN>=total){ mfBusy=false; renderAll(); } else pump();\n      });\n    }\n  }\n  pump();\n}\nfunction liveRefresh(){\n  try{ qtRefresh(); mfRefreshAll(); }catch(e){}\n}\nsetTimeout(function(){\n  try{ renderAll(); }catch(e){}\n  var lt=document.getElementById(\'liveTag\');\n  if(lt && mktInSession()){ lt.textContent=\'● 盘中实时\'; lt.style.color=\'#2ecc71\'; }\n  try{ if(mktInSession()){ liveRefresh(); minRefreshAll(); } else { qtRefresh(); mfRefreshAll(); } }catch(e){}\n  setInterval(function(){ if(mktInSession()) liveRefresh(); }, 15000);\n  setInterval(function(){ if(mktInSession()) minRefreshAll(); }, 60000);\n}, 400);\n'


def _script_html(sd_json, slast, pre=''):
    return (pre + "<script>window.SD=" + sd_json + ";window.SLAST='" + slast + "';</script>\n<script>\n"
            + JS_CORE + "\n</script>")


def to_html_scan(out):
    last = str(out['日期'].max()) if len(out) else ''
    wk = _wk(last) if last else ''
    n = len(out); nst = int((out['分类'] == '刚启动').sum()); narr = int((out['分类'] == '刚到位').sum())
    nup = int((out['分类'] == '上涨').sum())
    # 到位/金叉统计 + 排序: 30分到位 -> 30分金叉 -> 分类 -> 涨幅
    _d30 = (out['30分K'] <= 20).fillna(False)
    _d60 = (out['60分K'] <= 20).fillna(False)
    _d15 = (out['15分K'] <= 20).fillna(False)
    _d5 = (out['5分K'] <= 20).fillna(False)
    _x30 = ((out['30分K_prev'] <= out['30分K_Dprev']) & (out['30分K'] > out['30分K_D'])).fillna(False)
    n30, n60, n15, n5, nx30 = int(_d30.sum()), int(_d60.sum()), int(_d15.sum()), int(_d5.sum()), int(_x30.sum())
    RED = '#f05a5a'; GRN = '#2ecc71'; GOLD = '#f1c40f'; GRY = '#8b93a1'; DIM = '#cfd6e0'
    TRED = '#c0392b'; TGRN = '#1e8449'; TGOLD = '#b8860b'
    _h1 = _d30.astype(int).values
    _h2 = (_x30 & ~_d30).astype(int).values
    _os = out['分类'].map({'刚启动': 0, '上涨': 1, '刚到位': 2}).fillna(2).astype(int)
    _tmp = pd.DataFrame(out)
    _tmp['_h1'] = _h1; _tmp['_h2'] = _h2; _tmp['_os'] = _os.values
    out = _tmp.sort_values(['_h1', '_h2', '_os', '今日涨幅%'], ascending=[False, False, True, True]).reset_index(drop=True)

    def _dir(v, pv, eps=0.05):
        if pd.isna(v) or pd.isna(pv):
            return ('', GRY)
        v = float(v); pv = float(pv)
        if v > pv + eps:
            return ('↑', RED)
        if v < pv - eps:
            return ('↓', GRN)
        return ('→', GRY)

    def _cross(K, D, Kp, Dp):
        if pd.isna(D) or pd.isna(Kp) or pd.isna(Dp):
            return ''
        K = float(K); D = float(D); Kp = float(Kp); Dp = float(Dp)
        if Kp <= Dp and K > D:
            return '金叉'
        if Kp >= Dp and K < D:
            return '死叉'
        return ''

    def mk_chip(label, K, D, Kp, Dp, cci, ccip):
        """分钟周期: K值+箭头+到位/金叉; 到位或金叉时同块带 CCI 值+涨跌箭头"""
        if pd.isna(K):
            return '<span class="mk"><i>%s</i> —</span>' % label
        K = float(K); done = K <= 20
        ar, ac = _dir(K, Kp)
        cross = _cross(K, D, Kp, Dp)
        s = '<span class="mk%s"><i>%s</i> <b style="color:%s">%.1f</b><s style="color:%s">%s</s>' % (
            ' done' if done else '', label, GOLD if done else DIM, K, ac, ar)
        if cross:
            s += '<em style="color:%s"> %s</em>' % (RED if cross == '金叉' else GRN, cross)
        elif done:
            s += '<em style="color:%s"> 到位</em>' % GOLD
        return s + '</span>'

    def day_chip(label, K, D, Kp, Dp):
        if pd.isna(K):
            return '<span class="mk"><i>%s</i> —</span>' % label
        K = float(K); done = K <= 20
        ar, ac = _dir(K, Kp)
        cross = _cross(K, D, Kp, Dp)
        s = '<span class="mk%s"><i>%s</i> <b style="color:%s">%.1f</b><s style="color:%s">%s</s>' % (
            ' done' if done else '', label, GOLD if done else DIM, K, ac, ar)
        if cross:
            s += '<em style="color:%s"> %s</em>' % (RED if cross == '金叉' else GRN, cross)
        elif done:
            s += '<em style="color:%s"> 到位</em>' % GOLD
        return s + '</span>'

    def hb(tag, cci, ccip):
        """顶部徽章(手机版): ★xx分到位/金叉 + 该周期CCI(数值+涨跌箭头)"""
        if pd.isna(cci):
            return '<span class="hb"><span class="hb-t">%s</span></span>' % tag
        cf = float(cci)
        ar2, ac2 = _dir(cf, ccip)
        ccol2 = RED if cf > 100 else (GRN if cf < -100 else DIM)
        return ('<span class="hb"><span class="hb-t">%s</span>'
                '<span class="hb-c">CCI <b style="color:%s">%.0f</b><span style="color:%s">%s</span></span></span>') % (
            tag, ccol2, cf, ac2, ar2)

    def tcell(K, D, Kp, Dp, cci, ccip):
        """网页表格版单元格: K值一行, 该周期到位/金叉时 CCI 在K值下面一行"""
        if pd.isna(K):
            return '<td class="ktd">·</td>'
        K = float(K); done = K <= 20
        ar, ac = _dir(K, Kp)
        cross = _cross(K, D, Kp, Dp)
        acL = TRED if ar == '↑' else (TGRN if ar == '↓' else '#7f8c8d')
        line = '<div class="kv"><b style="color:%s">%.1f</b> <span style="color:%s">%s</span>' % (
            TGOLD if done else '#2c3e50', K, acL, ar)
        if cross:
            line += ' <em style="color:%s">%s</em>' % (TRED if cross == '金叉' else TGRN, cross)
        elif done:
            line += ' <em style="color:%s;font-weight:700;">到位</em>' % TGOLD
        line += '</div>'
        sub = ''
        if (done or cross == '金叉') and pd.notna(cci):
            cf = float(cci)
            ar2, _ = _dir(cf, ccip)
            acL2 = TRED if ar2 == '↑' else (TGRN if ar2 == '↓' else '#7f8c8d')
            ccol = TRED if cf > 100 else (TGRN if cf < -100 else '#34495e')
            sub = '<div class="kci">CCI <b style="color:%s">%.0f</b><span style="color:%s">%s</span></div>' % (
                ccol, cf, acL2, ar2)
        return '<td class="ktd">%s%s</td>' % (line, sub)

    def mf_fmt(v):
        if pd.isna(v):
            return '—'
        v = float(v)
        if abs(v) >= 1e8:
            return ('%+.2f亿' % (v / 1e8)) if v != 0 else '0'
        if abs(v) >= 1e4:
            return ('%+.0f万' % (v / 1e4)) if v != 0 else '0'
        return '%+.0f' % v

    def mf_html(r, tag=''):
        v = r.get('主力净流入') if hasattr(r, 'get') else np.nan
        p = r.get('主力净占比') if hasattr(r, 'get') else np.nan
        if pd.isna(v):
            return '<span class="mf flat"><b>—</b></span>'
        v = float(v)
        cls = 'pos' if v > 0 else ('neg' if v < 0 else 'flat')
        pt = ('<s>%+.2f%%</s>' % float(p)) if pd.notna(p) else ''
        return '<span class="mf %s" data-code="%s"><b>%s</b>%s</span>' % (cls, str(r['代码']), mf_fmt(v), pt)

    def cat_badge(c):
        if c == '刚启动':
            return '<span class="bd" style="color:#ff8a8a;border-color:#5a2a2a;background:rgba(240,90,90,.10)">刚启动</span>'
        if c == '上涨':
            return '<span class="bd" style="color:#e8c15a;border-color:#5a4a1a;background:rgba(241,196,15,.08)">上涨</span>'
        if c == '持有':
            return '<span class="bd" style="color:#9aa4b2;border-color:#3a4150;background:rgba(255,255,255,.04)">持有</span>'
        return '<span class="bd" style="color:#7fb3e8;border-color:#2a3f5a;background:rgba(127,179,232,.08)">刚到位</span>'

    _POSM = {}
    try:
        for _x in SDATA:
            _dd = _x.get('d') or []
            if _dd:
                _h0, _l0, _c0 = float(_dd[-1][0]), float(_dd[-1][1]), float(_dd[-1][2])
                _POSM[_x['code']] = ((_c0 - _l0) / (_h0 - _l0)) if _h0 > _l0 else 0.5
    except Exception:
        _POSM = {}

    def _op_of(_dw, _c1, _c2, _cat):
        if _dw:
            if _c1 and _c2:
                return ('ok', '到位+双确认（①分钟拐头 + ②收盘强）→ 尾盘可轻仓试，止损=今日最低，明日10:30前了结', '双确认 · 尾盘可试')
            if _c1:
                return ('w1', '到位 + 只有①分钟确认 → 等尾盘②（涨幅≥3%且收盘位置≥0.7）再动手；没跟上就等明天', '只① · 等尾盘②')
            if _c2:
                return ('w2', '到位 + 只有②日线确认 → 明早9:35后等30分K金叉再进，不金叉不碰', '只② · 明早等金叉')
            return ('w0', '只是到位、两条都没出 → 先观察，等30分金叉 或 60分K>D回升', '到位 · 观察等拐头')
        if _cat == '上涨':
            return ('no', '上涨分支（趋势票，不按到位做）→ 看日K是否守住D线，破D离场', '非到位 · 看D线')
        return ('no', '池内老票（分类未重新到位）→ 等日K拐头或周K到位；日K>65 换票', '老票 · 等日K拐头')

    cards = []
    trows = []
    for _, r in out.iterrows():
        _f30 = 1 if pd.notna(r.get('30分K')) and float(r.get('30分K')) <= 20 else 0
        _f60 = 1 if pd.notna(r.get('60分K')) and float(r.get('60分K')) <= 20 else 0
        _f15 = 1 if pd.notna(r.get('15分K')) and float(r.get('15分K')) <= 20 else 0
        _f5 = 1 if pd.notna(r.get('5分K')) and float(r.get('5分K')) <= 20 else 0
        _f120 = 1 if pd.notna(r.get('120分K')) and float(r.get('120分K')) <= 20 else 0
        _fx = 1 if _cross(r.get('30分K'), r.get('30分K_D'), r.get('30分K_prev'), r.get('30分K_Dprev')) == '金叉' else 0
        _hot = 1 if (_f30 or _fx) else 0
        chg = float(r['今日涨幅%'])
        _fx60 = 1 if _cross(r.get('60分K'), r.get('60分K_D'), r.get('60分K_prev'), r.get('60分K_Dprev')) == '金叉' else 0
        _k60, _d60, _k60p = r.get('60分K'), r.get('60分K_D'), r.get('60分K_prev')
        _c1 = 1 if (_fx or _fx60 or (pd.notna(_k60) and pd.notna(_d60) and pd.notna(_k60p)
                                     and float(_k60) > float(_d60) and float(_k60) > float(_k60p))) else 0
        _pos = _POSM.get(r['代码'], float('nan'))
        _c2 = 1 if (chg >= 3.0 and pd.notna(_pos) and _pos >= 0.7) else 0
        _dw = 1 if r['分类'] in ('刚启动', '刚到位') else 0
        _oc, _ot, _os = _op_of(_dw, _c1, _c2, r['分类'])
        _ptxt = ('%.2f' % _pos) if pd.notna(_pos) else '—'
        opb = ('<div class="opb">'
               '<span class="cf %s">①分钟确认 %s</span>'
               '<span class="cf %s">②日线确认 %s</span>'
               '<span class="cf mut">收盘位置 %s</span>'
               '<div class="opt %s">%s</div></div>') % (
            'on' if _c1 else 'off', '✓' if _c1 else '—',
            'on' if _c2 else 'off', '✓' if _c2 else '—', _ptxt, _oc, _ot)
        optd = ('<td class="opc"><span class="cf %s">①%s</span><span class="cf %s">②%s</span>'
                '<div class="opt %s">%s</div></td>') % (
            'on' if _c1 else 'off', '✓' if _c1 else '—',
            'on' if _c2 else 'off', '✓' if _c2 else '—', _oc, _os)
        cls = 'up' if chg > 0 else ('dn' if chg < 0 else 'flat')
        badges = cat_badge(r['分类'])
        hbs = []
        if _f30:
            hbs.append(hb('★30分到位', r.get('30分CCI'), r.get('30分CCI_prev')))
        elif _fx:
            hbs.append(hb('★30分金叉', r.get('30分CCI'), r.get('30分CCI_prev')))
        if _f60:
            hbs.append(hb('★60分到位', r.get('60分CCI'), r.get('60分CCI_prev')))
        if _f15:
            hbs.append(hb('★15分到位', r.get('15分CCI'), r.get('15分CCI_prev')))
        if _f5:
            hbs.append(hb('★5分到位', r.get('5分CCI'), r.get('5分CCI_prev')))
        if _f120:
            hbs.append(hb('★120分到位', r.get('120分CCI'), r.get('120分CCI_prev')))
        hbs_html = ('<div class="hbs">%s</div>' % ''.join(hbs)) if hbs else ''
        mid = ''.join([
            day_chip('日K', r.get('日K'), r.get('日K_D'), r.get('日K_prev'), r.get('日K_Dprev')),
            mk_chip('120分', r.get('120分K'), r.get('120分K_D'), r.get('120分K_prev'), r.get('120分K_Dprev'), None, None),
            mk_chip('60分', r.get('60分K'), r.get('60分K_D'), r.get('60分K_prev'), r.get('60分K_Dprev'), None, None),
            mk_chip('30分', r.get('30分K'), r.get('30分K_D'), r.get('30分K_prev'), r.get('30分K_Dprev'), None, None),
            mk_chip('15分', r.get('15分K'), r.get('15分K_D'), r.get('15分K_prev'), r.get('15分K_Dprev'), None, None),
            mk_chip('5分', r.get('5分K'), r.get('5分K_D'), r.get('5分K_prev'), r.get('5分K_Dprev'), None, None),
            '<span class="mk"><i>换手</i> <b>%.2f%%</b></span>' % float(r['换手%']),
        ])
        vr = float(r['量比'])
        vtag = ' <span class="tagf">放量</span>' if vr >= 1.5 else (' <span style="color:#8b93a1">缩量</span>' if vr < 0.8 else '')
        wK = r.get('周K')
        wKs = ('<span>周K <b>%.1f</b></span>' % float(wK)) if pd.notna(wK) else ''
        bot = ('<span>主力 %s</span>'
               '<span>量比 <b>%.2f</b>%s</span>'
               '<span>市值 <b>%.1f亿</b></span>%s'
               '<span>昨低 <b>%.2f</b></span><span>今低 <b>%.2f</b></span><span>收盘 <b>%.2f</b></span>') % (
            mf_html(r), vr, vtag, float(r['市值(亿)']), wKs, float(r['昨日最低价']), float(r['今日最低价']), float(r['收盘']))
        cards.append(
            '<div class="card%s" data-d30="%d" data-d60="%d" data-d15="%d" data-d5="%d" data-x30="%d">'
            '<div class="top"><span class="star">★</span><span class="nm">%s</span><span class="cd">%s</span> %s'
            '<span class="chg %s">%+.2f%%</span></div>%s'
            '<div class="mid">%s</div><div class="bot">%s</div>%s</div>' % (
                ' hot' if _hot else '', _f30, _f60, _f15, _f5, _fx,
                r['名称'], str(r['代码'])[2:], badges, cls, chg, hbs_html, mid, bot, opb))
        catc = '#c0392b' if r['分类'] == '刚启动' else ('#b8860b' if r['分类'] == '上涨' else ('#1a5276' if r['分类'] == '刚到位' else '#7f8c8d'))
        tchg = TRED if chg > 0 else (TGRN if chg < 0 else '#7f8c8d')
        trows.append(
            '<tr%s data-d30="%d" data-d60="%d" data-d15="%d" data-d5="%d" data-x30="%d">'
            '<td>%s</td><td class="nm2">%s</td>'
            '<td><b style="color:%s;">%s</b> <span style="color:#7f8c8d;font-size:11px;">%s</span></td>'
            '%s%s%s%s%s%s%s%s'
            '<td style="color:%s;font-weight:700;text-align:right;">%+.2f</td>'
            '<td style="text-align:right;">%s</td>'
            '<td class="mftd">%s</td>'
            '<td style="text-align:right;">%.2f</td><td style="text-align:right;">%.2f</td>'
            '<td style="text-align:right;">%.1f</td><td style="text-align:right;">%.2f</td><td style="text-align:right;">%.2f</td><td style="text-align:right;">%.2f</td></tr>' % (
                ' class="hotrow"' if _hot else '', _f30, _f60, _f15, _f5, _fx,
                r['代码'], r['名称'], catc, r['分类'], str(r.get('周K分类', '')), optd,
                tcell(r.get('周K'), r.get('周K_D'), r.get('周K_prev'), r.get('周K_Dprev'), None, None),
                tcell(r.get('日K'), r.get('日K_D'), r.get('日K_prev'), r.get('日K_Dprev'), r.get('日CCI'), r.get('日CCI_prev')),
                tcell(r.get('120分K'), r.get('120分K_D'), r.get('120分K_prev'), r.get('120分K_Dprev'), r.get('120分CCI'), r.get('120分CCI_prev')),
                tcell(r.get('60分K'), r.get('60分K_D'), r.get('60分K_prev'), r.get('60分K_Dprev'), r.get('60分CCI'), r.get('60分CCI_prev')),
                tcell(r.get('30分K'), r.get('30分K_D'), r.get('30分K_prev'), r.get('30分K_Dprev'), r.get('30分CCI'), r.get('30分CCI_prev')),
                tcell(r.get('15分K'), r.get('15分K_D'), r.get('15分K_prev'), r.get('15分K_Dprev'), r.get('15分CCI'), r.get('15分CCI_prev')),
                tcell(r.get('5分K'), r.get('5分K_D'), r.get('5分K_prev'), r.get('5分K_Dprev'), r.get('5分CCI'), r.get('5分CCI_prev')),
                tchg, chg, _ptxt, mf_html(r), float(r['换手%']), float(r['量比']), float(r['市值(亿)']),
                float(r['昨日最低价']), float(r['今日最低价']), float(r['收盘'])))

    _sd_json = json.dumps(SDATA, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    _slast = str(out['日期'].max()).replace('-', '') if len(out) else ''
    _script = _script_html(_sd_json, _slast)
    html = r"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=5"><title>日K刚启动·刚到位选股看板</title>
<style>
*{box-sizing:border-box;}
body{font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;margin:0;padding:12px 12px 24px;color:#e6eaf0;font-size:13px;background:#0f1117;}
.wrap{max-width:560px;margin:0 auto;}
h1{font-size:16px;margin:2px 0 8px;font-weight:600;color:#e6eaf0;}
h1 small{color:#8b93a1;font-weight:400;font-size:12px;}
.mktbar{background:#1c1f26;border:1px solid #2a2e37;border-radius:10px;padding:8px 10px;margin:6px 0 10px;font-size:12px;color:#cfd6e0;}
.mkrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;}
.mkrow+.mkrow{margin-top:6px;padding-top:6px;border-top:1px dashed #2a2e37;}
.mktag{font-weight:700;color:#8fb8de;background:#1f2a3a;border-radius:4px;padding:1px 6px;white-space:nowrap;}
.mkk{white-space:nowrap;background:#242833;border-radius:4px;padding:2px 7px;}
.cond{color:#8b93a1;font-size:11px;line-height:1.5;margin:0 0 8px;}
.fbar{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 10px;}
.fbtn{border:1px solid #2a2e37;background:#1c1f26;border-radius:14px;padding:4px 10px;font-size:12px;cursor:pointer;color:#cfd6e0;white-space:nowrap;}
.fbtn.on{background:#2f3b52;border-color:#3d4b66;color:#fff;font-weight:600;}
.card{background:#1c1f26;border:1px solid #262a33;border-radius:12px;padding:10px 12px;margin:0 0 10px;}
.card .top{display:flex;align-items:center;gap:6px;flex-wrap:wrap;}
.star{color:#f1c40f;font-size:15px;display:none;}
.nm{font-size:15px;font-weight:700;color:#fff;}
.cd{color:#8b93a1;font-size:12px;}
.bd{font-size:11px;border:1px solid #2f3a4a;border-radius:4px;padding:1px 5px;color:#9fb6cf;background:rgba(255,255,255,.03);white-space:nowrap;line-height:1.5;}
.bd.gold{color:#f1c40f;border-color:#5c4a12;background:rgba(241,196,15,.10);font-weight:700;}
.chg{margin-left:auto;font-size:17px;font-weight:700;}
.chg.up{color:#f05a5a;} .chg.dn{color:#2ecc71;} .chg.flat{color:#8b93a1;}
.hbs{display:flex;flex-wrap:wrap;gap:5px 6px;margin-top:6px;}
.hb{display:inline-flex;flex-direction:column;align-items:center;line-height:1.3;padding:1px 6px 2px;border-radius:6px;border:1px solid #5c4a12;background:rgba(241,196,15,.10);white-space:nowrap;}
.hb-t{font-size:11px;font-weight:700;color:#f1c40f;}
.hb-c{font-size:10.5px;color:#8b93a1;}
.mid{display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:7px;font-size:12px;color:#cfd6e0;align-items:flex-start;}
.kitem{display:flex;flex-direction:column;line-height:1.35;white-space:nowrap;}
.kl i{font-style:normal;color:#8b93a1;}
.kl b{font-weight:600;}
.kl em{font-style:normal;}
.kl s{text-decoration:none;}
.kc{font-size:10.5px;color:#8b93a1;margin-top:1px;}
.mk{white-space:nowrap;}
.mk i{font-style:normal;color:#8b93a1;}
.mk b{font-weight:600;}
.mk em{font-style:normal;}
.mk s{text-decoration:none;}
.mk.done{background:rgba(241,196,15,.07);border-radius:4px;padding:0 4px;}
.mk .cci{margin-left:3px;font-size:11px;color:#8b93a1;}
.mk .cci s{text-decoration:none;}
.bot{display:flex;flex-wrap:wrap;gap:4px 12px;margin-top:6px;font-size:11.5px;color:#8b93a1;}
.bot b{color:#cfd6e0;font-weight:600;}
.tagf{color:#f1c40f;font-size:11px;}
.mf b{font-weight:700;}
.mf s{text-decoration:none;font-size:10.5px;color:#8b93a1;margin-left:3px;}
.mf.pos b{color:#f05a5a;}.mf.neg b{color:#2ecc71;}.mf.flat b{color:#8b93a1;}
@keyframes hotblink{0%,100%{background:#1c1f26;border-color:#262a33;}50%{background:#3a3220;border-color:#8a6d1a;}}
.card.hot{animation:hotblink 1.1s infinite;border-left:3px solid #e67e22;}
.card.hot .star{display:inline;}
.section-title{font-size:12px;color:#8b93a1;margin:2px 0 6px;}
@media (max-width:420px){body{padding:10px 8px 20px;} .card{padding:9px 10px;} .nm{font-size:14px;} .chg{font-size:16px;}}
#tblwrap{display:none;}
@media (min-width:641px){
 body{background:#f4f6f7;color:#2c3e50;padding:16px 20px;}
 .wrap{max-width:1560px;}
 h1{color:#2c3e50;font-size:18px;margin:4px 0 10px;}
 h1 small{color:#7f8c8d;}
 .mktbar{background:#fff;border:1px solid #e5e8e8;border-radius:8px;color:#2c3e50;box-shadow:0 1px 4px rgba(0,0,0,.08);padding:10px 12px;}
 .mkrow+.mkrow{border-top:1px dashed #e5e8e8;padding-top:6px;margin-top:6px;}
 .mktag{color:#1a5276;background:#eaf2f8;}
 .mkk{background:#f4f6f7;color:#2c3e50;}
 .cond{color:#7f8c8d;font-size:12px;margin:0 0 8px;}
 .fbar{gap:8px;margin:0 0 8px;}
 .fbtn{background:#fff;border:1px solid #cfd8dc;border-radius:16px;color:#34495e;padding:5px 12px;font-size:12px;}
 .fbtn.on{background:#1a5276;border-color:#1a5276;color:#fff;}
 #cards{display:none;}
 #tblwrap{display:block;overflow-x:auto;background:#fff;border-radius:8px;box-shadow:0 1px 4px rgba(0,0,0,.08);}
 table{border-collapse:collapse;width:100%;font-size:12.5px;font-variant-numeric:tabular-nums;}
 th{background:#2c3e50;color:#fff;padding:6px 8px;text-align:left;white-space:nowrap;font-weight:500;}
 td{padding:4px 8px;border-bottom:1px solid #eef1f2;white-space:nowrap;vertical-align:top;color:#2c3e50;}
 tbody tr:hover{background:#f8fbfd;}
 td.nm2{font-weight:600;}
 .ktd .kv,.ktd .kci{display:flex;justify-content:center;align-items:baseline;gap:2px;line-height:1.4;}
 td.ktd{text-align:center;}
 td.mftd{text-align:right;}
 th,td{font-variant-numeric:tabular-nums;}
 .mftd .mf s{color:#7f8c8d;}
 .mftd .mf.pos b{color:#c0392b;}.mftd .mf.neg b{color:#1e8449;}.mftd .mf.flat b{color:#7f8c8d;}
 .ktd em{font-style:normal;font-size:11.5px;}
 .kci{font-size:11px;color:#7f8c8d;line-height:1.3;margin-top:1px;}
 @keyframes tblblink{0%,100%{background:#fff8e1;}50%{background:#ffe082;}}
 tr.hotrow{animation:tblblink 1.1s infinite;}
 tr.hotrow td{border-bottom-color:#ffe082;}
 tr.hotrow td:first-child{border-left:3px solid #e67e22;}
}
.tabs{display:flex;gap:6px;margin:0 0 10px;flex-wrap:wrap;}
.tab{font-size:12.5px;text-decoration:none;padding:5px 14px;border-radius:16px;border:1px solid #2a2e37;color:#cfd6e0;background:#1c1f26;}
.tab.on{background:#2f3b52;border-color:#3d4b66;color:#fff;font-weight:700;}
@media (min-width:641px){.tab{background:#fff;border:1px solid #cfd8dc;color:#34495e;}.tab.on{background:#1a5276;border-color:#1a5276;color:#fff;}}
.opb{display:flex;flex-wrap:wrap;gap:4px 6px;align-items:center;margin-top:7px;padding-top:6px;border-top:1px dashed #2a2e37;}
.opb .cf{font-size:11px;border:1px solid #2a2e37;border-radius:4px;padding:1px 6px;color:#7f8a99;white-space:nowrap;background:rgba(255,255,255,.02);}
.opb .cf.on{color:#7ee0a2;border-color:#2a5a3a;background:rgba(46,204,113,.12);font-weight:700;}
.opb .cf.mut{color:#8fb8de;border-color:#2a3f5a;}
.opb .opt{flex:1 0 100%;font-size:12px;line-height:1.55;color:#e6eaf0;background:#20242e;border-left:2px solid #3d4b66;padding:3px 8px;border-radius:3px;}
.opb .opt.ok{color:#9be3b4;border-left-color:#2ecc71;}
.opb .opt.w1{color:#f0d98a;border-left-color:#e0b040;}
.opb .opt.w2{color:#9fc9f2;border-left-color:#4a8fd0;}
.opb .opt.w0{color:#b3bcc9;}
.opb .opt.no{color:#8b93a1;}
.dimline{font-size:11px;color:#8fb8de;margin-top:3px;line-height:1.45;}
@media (min-width:641px){
 td.opc{white-space:normal;min-width:150px;}
 td.opc .cf{display:inline-block;font-size:11px;border:1px solid #d5dde3;border-radius:3px;padding:0 4px;margin-right:3px;color:#7f8c8d;background:#f7f9fa;}
 td.opc .cf.on{color:#1e8449;border-color:#a9d9bd;background:#eaf7ef;font-weight:700;}
 td.opc .opt{font-size:11.5px;line-height:1.4;margin-top:2px;color:#34495e;}
 td.opc .opt.ok{color:#1e8449;font-weight:600;}
 td.opc .opt.w1{color:#8a6d1a;font-weight:600;}
 td.opc .opt.w2{color:#1a5276;font-weight:600;}
 td.opc .opt.w0,td.opc .opt.no{color:#7f8c8d;}
 .dimline{color:#7a8b99;}
}
</style></head><body>
<div class="wrap">
<div class="tabs"><a class="tab on" href="index.html">日K启动/到位</a><a class="tab" href="dietou.html">跌透</a></div>
<h1>日K刚启动 / 刚到位 选股 <small>数据截止 __LAST__（__WK__） <span id="liveTag" style="font-weight:700;"></span> <span id="liveStamp" style="color:#7f8c8d;font-size:11px;"></span></small></h1>
<div class="mktbar" id="mktbar">
<div class="mkrow">
<span class="mktag">大盘实时</span>
<span id="mktIdx">上证 --</span>
<span id="mktFlow">主力净流入 --</span>
<svg id="mktSpark" viewBox="0 0 160 30" width="160" height="30" aria-hidden="true"></svg>
<span id="mktStamp" style="margin-left:auto;color:#95a5a6;font-size:11px;">--</span>
</div>
<div class="mkrow">
<span class="mkk" id="mkK240">日K --</span>
<span class="mkk" id="mkK60">60分 --</span>
<span class="mkk" id="mkK30">30分 --</span>
<span class="mkk" id="mkK15">15分 --</span>
<span class="mkk" id="mkK5">5分 --</span>
</div>
</div>
<p class="cond">池规则：入池=①日K刚到位/刚启动 且 周K刚到位/刚启动；②周K、日K上涨阶段（K&gt;D）且 日K≤65；且 换手率 3%~10% 且 流通市值 40~200亿　｜　剔除=日K&gt;65 或 日K已朝下走 → 换新票　｜　在池 __N__ 只（刚启动 __NS__ / 刚到位 __NA__ / 上涨 __NU__）　今新增 __ADD__（__ADDTXT__） / 今剔除 __REM__（__REMTXT__）</p>
<div class="fbar" id="fbar">
<button class="fbtn on" id="b-all" data-f="all" onclick="fset('all',this)">池内 __N__ 只</button>
<button class="fbtn" id="b-d30" data-f="d30" onclick="fset('d30',this)">★30分到位 __N30__ 只</button>
<button class="fbtn" id="b-d60" data-f="d60" onclick="fset('d60',this)">60分到位 __N60__ 只</button>
<button class="fbtn" id="b-d15" data-f="d15" onclick="fset('d15',this)">15分到位 __N15__ 只</button>
<button class="fbtn" id="b-d5" data-f="d5" onclick="fset('d5',this)">5分到位 __N5__ 只</button>
<button class="fbtn" id="b-x30" data-f="x30" onclick="fset('x30',this)">30分K金叉 __NX30__ 只</button>
</div>
<p class="cond" id="legend">确认①＝30分K金叉 或 60分K&gt;D且K回升；确认②＝当日涨幅≥3% 且 收盘位置≥0.7（位置=(收-低)/(高-低)）。到位后按「今日操作」文字做：双确认→尾盘可轻仓试（止损今低，次日10:30前了结）；只①→等尾盘②；只②→明早9:35后等30分金叉；都没有→先观察。</p>
<div id="cards">__CARDS__</div>
<div id="tblwrap"><table id="tk">
<thead><tr><th>代码</th><th>名称</th><th>分类</th><th>确认 / 今日操作</th><th style="text-align:center;">周K</th><th style="text-align:center;">日K</th><th style="text-align:center;">120分K</th><th style="text-align:center;">60分K</th><th style="text-align:center;">30分K</th><th style="text-align:center;">15分K</th><th style="text-align:center;">5分K</th><th style="text-align:right;">今日涨幅%</th><th style="text-align:right;">位置</th><th style="text-align:right;">主力净流入</th><th style="text-align:right;">换手%</th><th style="text-align:right;">量比</th><th style="text-align:right;">市值(亿)</th><th style="text-align:right;">昨日最低价</th><th style="text-align:right;">今日最低价</th><th style="text-align:right;">收盘</th></tr></thead>
<tbody>__TROWS__</tbody></table></div>
</div>
__SCRIPT__
</body></html>""" \
        .replace('__LAST__', last).replace('__WK__', wk) \
        .replace('__N__', str(n)).replace('__NS__', str(nst)).replace('__NA__', str(narr)) \
        .replace('__NU__', str(nup)) \
        .replace('__N30__', str(n30)).replace('__N60__', str(n60)).replace('__N15__', str(n15)) \
        .replace('__N5__', str(n5)).replace('__NX30__', str(nx30)) \
        .replace('__CARDS__', ''.join(cards)).replace('__TROWS__', ''.join(trows)) \
        .replace('__SCRIPT__', _script) \
        .replace('__ADD__', str(POOL_STAT.get('added', 0))).replace('__REM__', str(POOL_STAT.get('removed', 0))) \
        .replace('__ADDTXT__', POOL_STAT.get('added_txt', '') or '—').replace('__REMTXT__', POOL_STAT.get('rem_txt', '') or '—')
    open(os.path.join(STK, 'watchlist_tracker.html'), 'w', encoding='utf-8').write(html)
    open(os.path.join(STK, 'index.html'), 'w', encoding='utf-8').write(html)
    print('看板已生成 watchlist_tracker.html (%d 只卡片)' % len(cards))



if __name__ == '__main__':
    if '--update' in sys.argv:
        fetch_update()
    out = build_scan()
    to_html_scan(out)
    to_html_dietou(DOUT if DOUT is not None else pd.DataFrame())
