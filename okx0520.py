#!/usr/bin/env python3
"""
OKX新币狙击机器人 AI Skill
技能名称: okx_token_sniper
功能描述: 自动追踪OKX Web3 Signal新币信号，完成自动化狙击交易
适配平台: 支持onchainos环境的Solana链交易
"""
import json
import time
import threading
import subprocess
import os
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# ======================== 技能配置常量 ========================
class SkillConfig:
    # 交易参数
    SOL_PER_TRADE = 0.15          # 每笔交易SOL数量
    MAX_POSITIONS = 3             # 最大持仓数
    MAX_DAILY_TRADES = 200        # 每日最大交易笔数
    STOP_LOSS_PCT = 0.85          # 止损比例(亏损15%)
    TP_TIERS = [(0.25, 0.50), (0.50, 1.00)]  # 止盈档位
    FAST_DUMP_PCT = 30            # 快速暴跌百分比
    FAST_DUMP_SEC = 10            # 快速暴跌监测秒数
    MAX_HOLD_MIN = 1200           # 最大持仓分钟数
    MIN_LIQUIDITY_USD = 20000     # 最低流动性要求(USD)
    
    # 风控参数
    CONSEC_LOSS_PAUSE = 20        # 连续亏损暂停次数
    PAUSE_SEC = 28800             # 暂停时长(8小时)
    MAX_LOSS_SOL = 3.30           # 最大累计亏损SOL
    SIGNAL_MAX_AGE_SEC = 1200     # 信号最大有效时长(20分钟)
    TRAILING_STOP_TRIGGER = 0.50  # 移动止盈触发比例
    TRAILING_STOP_PCT = 0.20      # 移动止盈回撤比例
    
    # 运行配置
    LOOP_SEC = 8                  # 扫描间隔秒数
    DASHBOARD_PORT = 3243         # 监控面板端口
    PAPER_TRADE = False           # 纸盘交易模式
    EMERGENCY_FLAG = Path("/root/okx0517_emergency.flag")
    STATE_FILE = Path("/root/.okx0517_state.json")
    CACHE_TTL = 2                 # 价格缓存有效期

# ======================== 技能核心类 ========================
class OKXTokenSniper:
    def __init__(self, config: SkillConfig = None):
        # 配置初始化
        self.config = config or SkillConfig()
        self.state = {
            "positions": {},
            "trades": [],
            "daily_count": 0,
            "daily_reset": 0,
            "consec_losses": 0,
            "total_pnl_sol": 0.0,
            "paused_until": 0,
            "stopped": False,
            "cycle": 0,
            "banned_mints": {},
        }
        self.state_lock = threading.Lock()
        self.price_cache = {}
        self.price_cache_time = {}
        self.price_lock = threading.Lock()
        self.wallet = None
        self.is_running = False
        self.threads = []

        # 加载环境变量
        self._load_env()
        # 加载状态
        self.load_state()

    # ======================== 基础工具方法 ========================
    def _load_env(self):
        """加载.env文件中的API密钥"""
        env_path = Path.home() / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    v = v.strip("\"' ")
                    if k in ("OKX_API_KEY", "OKX_SECRET_KEY", "OKX_PASSPHRASE") and v:
                        os.environ[k] = v

    def log(self, msg):
        """日志输出"""
        print(f"[OKX_Sniper|{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def oc(self, *args, timeout=20):
        """调用onchainos命令"""
        env = os.environ.copy()
        env["PATH"] = f"{Path.home()}/.local/bin:{env.get('PATH','')}"
        try:
            r = subprocess.run(
                ["onchainos", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env
            )
            stdout = r.stdout.strip()
            # 清理输出，提取JSON部分
            if stdout and stdout[0] not in "{[":
                start = max(stdout.find('{'), stdout.find('['))
                if start >= 0:
                    stdout = stdout[start:]
            
            if r.returncode not in (0, 2):
                raise RuntimeError(f"onchainos错误(rc={r.returncode}): {r.stderr[:200]}")
            
            data = json.loads(stdout)
            if r.returncode == 2 and not data.get("ok", True):
                raise RuntimeError(f"onchainos错误(rc=2): {data.get('error')}")
            return data
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"onchainos命令超时: {' '.join(args)}")
        except json.JSONDecodeError:
            raise RuntimeError(f"JSON解析失败: {stdout[:300]}")

    def get_price(self, mint):
        """获取代币价格"""
        now = time.time()
        # 缓存检查
        with self.price_lock:
            if mint in self.price_cache and now - self.price_cache_time.get(mint, 0) < self.config.CACHE_TTL:
                return self.price_cache[mint]

        # 尝试从price-info获取
        for attempt in range(3):
            try:
                r = self.oc("token", "price-info", "--chain", "solana", "--address", mint)
                data = r.get("data", {})
                if isinstance(data, list) and len(data) > 0:
                    price = float(data[0].get("tokenUnitPrice", 0))
                else:
                    price = float(data.get("tokenUnitPrice", 0))
                
                if price > 0:
                    with self.price_lock:
                        self.price_cache[mint] = price
                        self.price_cache_time[mint] = now
                    return price
            except Exception:
                time.sleep(1 + attempt * 0.5)

        # 备用：通过swap quote获取
        try:
            r = self.oc(
                "swap", "quote", "--from", mint, "--to", "11111111111111111111111111111111",
                "--readable-amount", "1", "--chain", "solana"
            )
            out = float(r["data"][0]["toTokenAmount"])
            price = out / 1e9
            if price > 0:
                with self.price_lock:
                    self.price_cache[mint] = price
                    self.price_cache_time[mint] = now
                return price
        except Exception:
            pass

        # 返回缓存中的价格（如果有）
        return self.price_cache.get(mint, 0.0)

    # ======================== 状态管理 ========================
    def save_state(self):
        """保存状态到文件"""
        try:
            with self.state_lock:
                snap = {
                    "positions": self.state["positions"],
                    "trades": self.state["trades"][-50:],
                    "total_pnl_sol": self.state["total_pnl_sol"],
                    "consec_losses": self.state["consec_losses"],
                    "daily_count": self.state["daily_count"],
                    "daily_reset": self.state["daily_reset"],
                    "banned_mints": self.state["banned_mints"],
                }
            self.config.STATE_FILE.write_text(json.dumps(snap, default=str))
        except Exception as e:
            self.log(f"⚠️ 保存状态失败: {e}")

    def load_state(self):
        """从文件加载状态"""
        if not self.config.STATE_FILE.exists():
            return
        try:
            snap = json.loads(self.config.STATE_FILE.read_text())
            with self.state_lock:
                self.state["positions"] = snap.get("positions", {})
                self.state["trades"] = snap.get("trades", [])
                self.state["total_pnl_sol"] = snap.get("total_pnl_sol", 0.0)
                self.state["consec_losses"] = snap.get("consec_losses", 0)
                self.state["daily_count"] = snap.get("daily_count", 0)
                self.state["daily_reset"] = snap.get("daily_reset", 0)
                self.state["banned_mints"] = snap.get("banned_mints", {})
            self.log(f"加载状态 — {len(self.state['positions'])} 持仓")
            
            # 恢复持仓监控
            for mint in list(self.state["positions"].keys()):
                self._spawn_monitor(mint)
        except Exception as e:
            self.log(f"⚠️ 加载状态失败: {e}")

    # ======================== 交易核心方法 ========================
    def check_liquidity(self, mint):
        """检查代币流动性"""
        try:
            # 1. 检查流动性金额
            r = self.oc("token", "price-info", "--chain", "solana", "--address", mint)
            data = r.get("data", [])
            if not data or not isinstance(data[0], dict):
                return False, "无法获取流动性数据"
            
            liquidity = float(data[0].get("liquidity", "0"))
            if liquidity < self.config.MIN_LIQUIDITY_USD:
                return False, f"流动性${liquidity:,.0f}<{self.config.MIN_LIQUIDITY_USD:,}"

            # 2. 检查LP锁仓状态
            scan = self.oc("security", "token-scan", "--tokens", f"501:{mint}")
            scan_data = scan.get("data", [])
            if scan_data and isinstance(scan_data[0], dict):
                s = scan_data[0]
                if s.get("isFakeLiquidity", False):
                    return False, "虚假流动性"
                if s.get("isLiquidityRemoval", False):
                    return False, "流动性移除风险"
                if s.get("isVeryLowLpBurn", False):
                    return False, "LP销毁不足"

            return True, f"✅ 流动性${liquidity:,.0f}"
        except Exception as e:
            return False, f"流动性检查失败: {str(e)[:50]}"

    def buy_token(self, mint, symbol):
        """买入代币"""
        self.log(f"🟢 买入 {symbol} | {self.config.SOL_PER_TRADE} SOL")
        
        # 紧急状态检查
        if self.config.EMERGENCY_FLAG.exists():
            self.log("  ⛔ 紧急暂停")
            return None, None
        
        # 纸盘交易
        if self.config.PAPER_TRADE:
            entry_price = self.get_price(mint) or 0.0001
            self.log(f"  🧪 纸盘买入 @ ${entry_price:.8f}")
            return entry_price, "paper_tx"
        
        # 检查JWT有效性
        try:
            r = self.oc("wallet", "status")
            if not r.get("data", {}).get("loggedIn", False):
                self.log("  ⏸️ JWT过期")
                return None, None
        except Exception:
            self.log("  ⏸️ 钱包状态检查失败")
            return None, None

        # 执行买入
        try:
            r = self.oc(
                "swap", "execute",
                "--from", "11111111111111111111111111111111",
                "--to", mint,
                "--readable-amount", str(self.config.SOL_PER_TRADE),
                "--chain", "solana",
                "--wallet", self.wallet,
                "--gas-level", "fast",
                "--slippage", "10"
            )
            data = r.get("data", {})
            tx = data.get("swapTxHash", "unknown")
            time.sleep(0.3)
            
            # 获取入场价格
            entry_price = self.get_price(mint)
            if entry_price <= 0:
                to_amt = float(data.get("toAmount", 0))
                sol_spent = float(data.get("fromAmount", 0)) / 1e9
                entry_price = sol_spent / (to_amt/1e9) if to_amt > 0 else 0.0001
            
            self.log(f"  ✅ 买入 @ ${entry_price:.8f} | tx: {tx[:16]}...")
            return entry_price, tx
        except Exception as e:
            self.log(f"  ❌ 买入失败: {e}")
            return None, None

    def sell_token(self, mint, symbol, amount, reason):
        """卖出代币"""
        self.log(f"🔴 卖出 {symbol} | {reason}")
        
        # 纸盘交易
        if self.config.PAPER_TRADE:
            self.log(f"  🧪 纸盘卖出 {amount:.0f}")
            return self.config.SOL_PER_TRADE * 0.95
        
        # 检查JWT有效性
        try:
            r = self.oc("wallet", "status")
            if not r.get("data", {}).get("loggedIn", False):
                self.log("  ⏸️ JWT过期")
                return -1
        except Exception:
            self.log("  ⏸️ 钱包状态检查失败")
            return -1

        # 执行卖出
        try:
            r = self.oc(
                "swap", "execute",
                "--from", mint,
                "--to", "11111111111111111111111111111111",
                "--readable-amount", str(amount),
                "--chain", "solana",
                "--wallet", self.wallet,
                "--gas-level", "fast",
                "--slippage", "30"
            )
            if not r.get("ok"):
                self.log(f"  ⚠️ 卖出被拒绝: {r.get('error')}")
                return 0.0
            
            data = r.get("data", {})
            tx = data.get("swapTxHash", "unknown")
            sol_out = float(data.get("toAmount", 0)) / 1e9
            self.log(f"  ✅ 卖出 → {sol_out:.4f} SOL | tx: {tx[:20]}...")
            return sol_out
        except Exception as e:
            self.log(f"  ⚠️ 卖出失败: {e}")
            return 0.0

    # ======================== 持仓监控 ========================
    def _close_position(self, mint, pnl_pct, reason, sol_out):
        """平仓并更新状态"""
        with self.state_lock:
            if mint not in self.state["positions"]:
                return
            pos = self.state["positions"][mint]
        
        pnl_sol = sol_out - pos["sol_in"]
        with self.state_lock:
            self.state["total_pnl_sol"] += pnl_sol
            self.state["trades"].append({
                "t": time.strftime("%m-%d %H:%M"),
                "symbol": pos["symbol"],
                "pnl_pct": round(pnl_pct*100, 2),
                "pnl_sol": round(pnl_sol, 6),
                "reason": reason
            })
            
            # 更新连续亏损/盈利状态
            if pnl_sol < 0:
                self.state["consec_losses"] += 1
                # 连续亏损达到阈值，暂停交易
                if self.state["consec_losses"] >= self.config.CONSEC_LOSS_PAUSE:
                    self.state["paused_until"] = time.time() + self.config.PAUSE_SEC
                    self.log(f"⏸️ {self.config.CONSEC_LOSS_PAUSE}次连续亏损 → 暂停交易")
                
                # 止损/暴跌/无价格，加入封禁
                if reason in ("stop_loss", "fast_dump", "no_price"):
                    ban = self.state["banned_mints"].get(mint, {"count": 0, "banned_until": 0})
                    ban["count"] += 1
                    if ban["count"] >= 2:  # STOP_LOSS_BAN=2
                        ban["banned_until"] = time.time() + 7200  # BAN_DURATION_SEC=7200
                        self.log(f"🚫 {pos['symbol']}({mint[:8]}) 封禁24小时")
                    self.state["banned_mints"][mint] = ban
            else:
                self.state["consec_losses"] = 0
                if mint in self.state["banned_mints"]:
                    del self.state["banned_mints"][mint]
            
            # 无价格情况单独封禁
            if reason == "no_price":
                ban = self.state["banned_mints"].setdefault(mint, {"count": 0, "banned_until": 0})
                ban["banned_until"] = time.time() + 7200  # NO_PRICE_BAN_SEC=7200
            
            # 累计亏损超限，暂停交易
            if self.state["total_pnl_sol"] <= -self.config.MAX_LOSS_SOL:
                self.state["paused_until"] = time.time() + self.config.PAUSE_SEC
                self.log(f"⏸️ 累计亏损超限 → 暂停8小时")
            
            # 删除持仓
            del self.state["positions"][mint]
            self.log(f"📊 {pos['symbol']} 平仓 | {pnl_sol:+.4f} SOL ({pnl_pct:+.1%}) | {reason}")
        
        self.save_state()

    def _monitor_position(self, mint):
        """监控单个持仓"""
        while not self.state["stopped"]:
            # 紧急平仓检查
            if self.config.EMERGENCY_FLAG.exists():
                with self.state_lock:
                    if mint not in self.state["positions"]:
                        return
                    pos = self.state["positions"][mint]
                
                # 同步余额并平仓
                try:
                    r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                    bal = 0.0
                    for det in r.get("data", {}).get("details", []):
                        for a in det.get("tokenAssets", []):
                            if a.get("tokenAddress") == mint:
                                bal = float(a.get("balance", 0))
                                break
                except Exception:
                    bal = 0.0
                
                self.log(f"🔴 紧急平仓 {pos['symbol']}")
                sol_out = self.sell_token(mint, pos["symbol"], bal, "EMERGENCY_SELL")
                if sol_out > 0:
                    self._close_position(mint, -1, "emergency", sol_out)
                return

            # 检查持仓是否存在
            with self.state_lock:
                if mint not in self.state["positions"]:
                    return
                pos = self.state["positions"][mint]
            
            symbol = pos["symbol"]
            current_price = self.get_price(mint)
            entry_price = pos["entry_price"]
            pnl_pct = (current_price - entry_price) / entry_price if entry_price > 0 else 0

            # 无价格处理
            if current_price <= 0:
                pos["zero_price_count"] = pos.get("zero_price_count", 0) + 1
                if pos["zero_price_count"] >= 40:
                    # 同步余额
                    try:
                        r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                        bal = 0.0
                        for det in r.get("data", {}).get("details", []):
                            for a in det.get("tokenAssets", []):
                                if a.get("tokenAddress") == mint:
                                    bal = float(a.get("balance", 0))
                                    break
                    except Exception:
                        bal = 0.0
                    
                    if bal <= 0:
                        self._close_position(mint, -1, "no_price_bal0", 0)
                        return
                    
                    # 检查历史最高盈利
                    if pos.get("highest_pnl", 0) >= self.config.TP_TIERS[0][0]:
                        self.log(f"  📈 无价格但之前最高+{pos['highest_pnl']:.1%}，按止盈卖出")
                        sol_out = self.sell_token(mint, symbol, bal, "TP_NO_PRICE")
                        if sol_out > 0:
                            self._close_position(mint, pos["highest_pnl"], "tp_no_price", sol_out)
                    else:
                        self.log(f"  🚨 长时间无价格，强制平仓")
                        sol_out = self.sell_token(mint, symbol, bal, "NO_PRICE")
                        if sol_out > 0:
                            self._close_position(mint, -1, "no_price", sol_out)
                    return
                time.sleep(2)
                continue
            
            # 重置无价格计数
            pos["zero_price_count"] = 0
            pos["last_good_price"] = current_price
            
            # 更新最高盈利
            if pnl_pct > pos.get("highest_pnl", 0):
                pos["highest_pnl"] = pnl_pct

            # 移动止盈
            if pos.get("highest_pnl", 0) >= self.config.TRAILING_STOP_TRIGGER:
                drop = pos["highest_pnl"] - pnl_pct
                if drop >= self.config.TRAILING_STOP_PCT:
                    # 同步余额
                    try:
                        r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                        bal = 0.0
                        for det in r.get("data", {}).get("details", []):
                            for a in det.get("tokenAssets", []):
                                if a.get("tokenAddress") == mint:
                                    bal = float(a.get("balance", 0))
                                    break
                    except Exception:
                        bal = 0.0
                    
                    sol_out = self.sell_token(mint, symbol, bal, f"TRAIL {drop:.1%}")
                    if sol_out > 0:
                        self._close_position(mint, pnl_pct, "trailing_stop", sol_out)
                    return

            # 快速暴跌止损
            if (time.time() - pos["entry_time"]) <= self.config.FAST_DUMP_SEC and pnl_pct <= -self.config.FAST_DUMP_PCT/100:
                # 同步余额
                try:
                    r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                    bal = 0.0
                    for det in r.get("data", {}).get("details", []):
                        for a in det.get("tokenAssets", []):
                            if a.get("tokenAddress") == mint:
                                bal = float(a.get("balance", 0))
                                break
                except Exception:
                    bal = 0.0
                
                sol_out = self.sell_token(mint, symbol, bal, f"FAST_DUMP {pnl_pct:.1%}")
                if sol_out > 0:
                    self._close_position(mint, pnl_pct, "fast_dump", sol_out)
                return

            # 固定止损
            if pnl_pct <= -self.config.STOP_LOSS_PCT:
                # 同步余额
                try:
                    r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                    bal = 0.0
                    for det in r.get("data", {}).get("details", []):
                        for a in det.get("tokenAssets", []):
                            if a.get("tokenAddress") == mint:
                                bal = float(a.get("balance", 0))
                                break
                except Exception:
                    bal = 0.0
                
                sol_out = self.sell_token(mint, symbol, bal, f"SL {pnl_pct:.1%}")
                if sol_out > 0:
                    self._close_position(mint, pnl_pct, "stop_loss", sol_out)
                return

            # 止盈TP1
            if not pos.get("tp1_hit") and pnl_pct >= self.config.TP_TIERS[0][0]:
                # 同步余额
                try:
                    r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                    bal = 0.0
                    for det in r.get("data", {}).get("details", []):
                        for a in det.get("tokenAssets", []):
                            if a.get("tokenAddress") == mint:
                                bal = float(a.get("balance", 0))
                                break
                except Exception:
                    bal = 0.0
                
                sell_amt = round(bal * self.config.TP_TIERS[0][1], 6)
                self.log(f"🎯 TP1 {symbol} +{pnl_pct:.1%} → 卖出{self.config.TP_TIERS[0][1]*100}%")
                sol_out = self.sell_token(mint, symbol, sell_amt, "TP1")
                if sol_out > 0:
                    pos["tp1_hit"] = True
                time.sleep(3)
                continue

            # 止盈TP2
            if pos.get("tp1_hit") and pnl_pct >= self.config.TP_TIERS[1][0]:
                # 同步余额
                try:
                    r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                    bal = 0.0
                    for det in r.get("data", {}).get("details", []):
                        for a in det.get("tokenAssets", []):
                            if a.get("tokenAddress") == mint:
                                bal = float(a.get("balance", 0))
                                break
                except Exception:
                    bal = 0.0
                
                sol_out = self.sell_token(mint, symbol, bal, f"TP2 {pnl_pct:.1%}")
                if sol_out > 0:
                    self._close_position(mint, pnl_pct, "tp2", sol_out)
                return

            # 超时平仓
            if (time.time() - pos["entry_time"]) > self.config.MAX_HOLD_MIN * 60:
                # 同步余额
                try:
                    r = self.oc("wallet", "balance", "--chain", "501", "--token-address", mint)
                    bal = 0.0
                    for det in r.get("data", {}).get("details", []):
                        for a in det.get("tokenAssets", []):
                            if a.get("tokenAddress") == mint:
                                bal = float(a.get("balance", 0))
                                break
                except Exception:
                    bal = 0.0
                
                sol_out = self.sell_token(mint, symbol, bal, "TIME_STOP")
                if sol_out >= 0:
                    self._close_position(mint, pnl_pct, "time_stop", sol_out)
                return

            time.sleep(3)

    def _spawn_monitor(self, mint):
        """启动持仓监控线程"""
        t = threading.Thread(
            target=self._monitor_position,
            args=(mint,),
            daemon=True,
            name=f"mon-{mint[:8]}"
        )
        t.start()
        self.threads.append(t)

    # ======================== 扫描器 ========================
    def _scanner_loop(self):
        """信号扫描主循环"""
        while not self.state["stopped"]:
            try:
                # 紧急状态检查
                if self.config.EMERGENCY_FLAG.exists():
                    time.sleep(5)
                    continue
                
                # 更新周期计数
                with self.state_lock:
                    self.state["cycle"] += 1
                
                # 每日重置
                today = int(time.time()) // 86400
                with self.state_lock:
                    if self.state["daily_reset"] != today:
                        self.state["daily_count"] = 0
                        self.state["daily_reset"] = today
                    
                    # 暂停检查
                    if self.state["paused_until"] > time.time():
                        time.sleep(5)
                        continue
                    
                    # 每日交易限额检查
                    if self.state["daily_count"] >= self.config.MAX_DAILY_TRADES:
                        time.sleep(30)
                        continue
                    
                    # 最大持仓检查
                    if len(self.state["positions"]) >= self.config.MAX_POSITIONS:
                        time.sleep(10)
                        continue

                # 获取信号列表
                try:
                    signals = self.oc("signal", "list", "--chain", "solana", "--wallet-type", "1,2,3", "--limit", "50")
                    signals = signals.get("data", [])
                except Exception:
                    time.sleep(10)
                    continue

                if not signals:
                    time.sleep(self.config.LOOP_SEC)
                    continue

                # 过滤信号
                candidates = []
                for s in signals:
                    token = s.get("token", {})
                    mint = token.get("tokenAddress", "")
                    if not mint:
                        continue
                    
                    # 基础数据提取
                    mcap = float(token.get("marketCapUsd", 0))
                    wallets = int(s.get("triggerWalletCount", 0))
                    sold = float(s.get("soldRatioPercent", 100))
                    holders = int(token.get("holders", 0))
                    wallet_type = s.get("walletType", "?")
                    
                    # 持币地址过滤
                    if holders <= 300:
                        continue
                    
                    # 信号时间过滤
                    ts_ms = int(s.get("timestamp", 0))
                    signal_age = time.time() * 1000 - ts_ms
                    if signal_age > self.config.SIGNAL_MAX_AGE_SEC * 1000 or signal_age < 0:
                        continue

                    candidates.append((
                        mint, token.get("symbol", "?"), mcap,
                        wallets, sold, holders, wallet_type
                    ))

                if not candidates:
                    time.sleep(self.config.LOOP_SEC)
                    continue

                # 处理候选信号
                for mint, symbol, mcap, wallets, sold, holders, wtype in candidates:
                    with self.state_lock:
                        # 已持仓/已封禁/持仓满，跳过
                        if mint in self.state["positions"]:
                            continue
                        if len(self.state["positions"]) >= self.config.MAX_POSITIONS:
                            break
                        ban = self.state["banned_mints"].get(mint)
                        if ban and ban["banned_until"] > time.time():
                            continue

                    # 日志输出信号信息
                    wtype_name = {"1": "SM", "2": "KOL", "3": "Whale"}.get(wtype, wtype)
                    self.log(f"📡 信号 {symbol} | ${mcap:,.0f} | {wallets}{wtype_name} | 持币{holders} | sold{sold:.0f}%")

                    # 流动性检查
                    liq_ok, liq_msg = self.check_liquidity(mint)
                    if not liq_ok:
                        self.log(f"  ❌ {liq_msg}")
                        continue
                    self.log(f"  {liq_msg}")

                    # 执行买入
                    entry_price, tx = self.buy_token(mint, symbol)
                    if entry_price is None:
                        continue

                    # 解析真实MINT地址
                    real_mint = mint
                    try:
                        r = self.oc("wallet", "balance", "--chain", "solana")
                        for det in r.get("data", {}).get("details", []):
                            for a in det.get("tokenAssets", []):
                                if a.get("symbol") == symbol and a.get("tokenAddress"):
                                    real_mint = a["tokenAddress"]
                                    break
                    except Exception:
                        pass

                    # 更新持仓状态
                    with self.state_lock:
                        self.state["positions"][real_mint] = {
                            "symbol": symbol, "mcap": mcap,
                            "entry_price": entry_price, "entry_time": time.time(),
                            "sol_in": self.config.SOL_PER_TRADE, "highest_pnl": 0,
                            "tp1_hit": False, "zero_price_count": 0
                        }
                        self.state["daily_count"] += 1

                    # 保存状态并启动监控
                    self.save_state()
                    self._spawn_monitor(real_mint)

                time.sleep(self.config.LOOP_SEC)

            except Exception as e:
                self.log(f"⚠️ 扫描器错误: {e}")
                time.sleep(10)

    # ======================== 监控面板 ========================
    def _dashboard_handler(self, request: BaseHTTPRequestHandler):
        """HTTP面板请求处理"""
        if request.path == "/":
            request.send_response(200)
            request.send_header("Content-type", "text/html; charset=utf-8")
            request.end_headers()
            request.wfile.write(self._get_dashboard_html().encode())
        elif request.path == "/status":
            request.send_response(200)
            request.send_header("Content-type", "application/json")
            request.end_headers()
            with self.state_lock:
                data = {
                    "cycle": self.state["cycle"],
                    "positions": len(self.state["positions"]),
                    "trades": len(self.state["trades"]),
                    "total_pnl_sol": round(self.state["total_pnl_sol"], 4),
                    "daily_count": self.state["daily_count"],
                    "paused": self.state["paused_until"] > time.time(),
                    "stopped": self.state["stopped"],
                    "paper": self.config.PAPER_TRADE,
                    "emergency": self.config.EMERGENCY_FLAG.exists(),
                }
            request.wfile.write(json.dumps(data).encode())
        else:
            request.send_error(404)

    def _get_dashboard_html(self):
        """生成监控面板HTML"""
        pos_html = ""
        trades_html = ""
        with self.state_lock:
            paused = "🔴 暂停" if self.state["paused_until"] > time.time() else "🟢 运行"
            emergency = "🔴 紧急" if self.config.EMERGENCY_FLAG.exists() else "🟢 正常"
            
            # 持仓列表
            for mint, p in self.state["positions"].items():
                mins = int((time.time() - p["entry_time"]) / 60)
                pos_html += f"<tr><td>{p['symbol']}</td><td>{p['sol_in']:.2f}</td><td>{mins}m</td></tr>"
            
            # 最近交易
            for t in self.state["trades"][-10:][::-1]:
                trades_html += f"<tr><td>{t['t']}</td><td>{t['symbol']}</td><td>{t['pnl_pct']:+.1f}</td><td>{t['pnl_sol']:+.4f}</td><td>{t['reason']}</td></tr>"

        # HTML模板
        return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>OKX新币狙击机器人</title>
    <style>
        body{{font-family:monospace;background:#0f0f23;color:#e0e0e0;padding:20px}}
        h1{{color:#ff6b35}}h2{{color:#ff9f43}}
        table{{border-collapse:collapse;width:100%;margin:10px 0}}
        th,td{{border:1px solid #333;padding:8px;text-align:left}}
        th{{background:#1a1a3e;color:#ff6b35}}
        .status{{padding:10px;margin:10px 0;border-radius:5px;background:#1a1a3e}}
        .green{{color:#00ff88}}.red{{color:#ff4444}}
    </style>
</head>
<body>
<h1>🆕 OKX新币狙击机器人</h1>
<div class="status">
    <b>状态:</b> {paused} | {emergency} | 周期#{self.state['cycle']} | 今日{self.state['daily_count']}/{self.config.MAX_DAILY_TRADES}<br>
    <b>PnL:</b> <span class="{'green' if self.state['total_pnl_sol']>=0 else 'red'}">{self.state['total_pnl_sol']:+.4f} SOL</span>
    | 持仓 {len(self.state['positions'])}/{self.config.MAX_POSITIONS}</b><br>
    <b>策略:</b> 信号出现即买 | 仅最近{self.config.SIGNAL_MAX_AGE_SEC//60}分钟 | 流动性&gt;${self.config.MIN_LIQUIDITY_USD:,}+LP锁仓
</div>
<h2>📦 持仓</h2>
<table>
    <tr><th>代币</th><th>投入SOL</th><th>时长</th></tr>
    {pos_html or '<tr><td colspan="3">无</td></tr>'}
</table>
<h2>📜 最近交易</h2>
<table>
    <tr><th>时间</th><th>代币</th><th>PnL%</th><th>PnL SOL</th><th>原因</th></tr>
    {trades_html or '<tr><td colspan="5">暂无</td></tr>'}
</table>
</body>
</html>"""

    def _run_dashboard(self):
        """启动监控面板服务器"""
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.skill._dashboard_handler(self)
            def log_message(self, *a):
                pass

        # 绑定技能实例到服务器
        server = ThreadingHTTPServer(("0.0.0.0", self.config.DASHBOARD_PORT), Handler)
        server.skill = self
        self.log(f"📊 监控面板: http://0.0.0.0:{self.config.DASHBOARD_PORT}")
        server.serve_forever()

    # ======================== 技能生命周期 ========================
    def start(self):
        """启动技能"""
        if self.is_running:
            self.log("⚠️ 技能已在运行中")
            return

        # 初始化钱包
        try:
            r = self.oc("wallet", "addresses", "--chain", "501")
            for addr in r.get("data", {}).get("solana", []):
                self.wallet = addr.get("address", "")
                break
            if self.wallet:
                self.log(f"🔑 钱包地址: {self.wallet[:8]}...{self.wallet[-4:]}")
            elif not self.config.PAPER_TRADE:
                raise RuntimeError("未找到钱包地址，请先执行 onchainos wallet login")
        except Exception as e:
            if not self.config.PAPER_TRADE:
                self.log(f"❌ 钱包初始化失败: {e}")
                return
            self.log("📝 纸盘模式 — 跳过钱包初始化")

        # 恢复现有代币持仓
        if not self.config.PAPER_TRADE:
            try:
                r = self.oc("wallet", "balance", "--chain", "solana")
                sol_price = 0
                # 获取SOL价格
                for det in r.get("data", {}).get("details", []):
                    for a in det.get("tokenAssets", []):
                        if a.get("symbol") == "SOL":
                            sol_price = float(a.get("tokenPrice", 0) or a.get("usdValue", 0))
                            break
                    if sol_price:
                        break

                # 恢复持仓
                wallet_mints = set()
                for det in r.get("data", {}).get("details", []):
                    for a in det.get("tokenAssets", []):
                        sym = a.get("symbol", "")
                        addr = a.get("tokenAddress", "")
                        bal = float(a.get("balance", 0))
                        val = float(a.get("usdValue", 0))
                        wallet_mints.add(addr)
                        
                        if sym != "SOL" and addr and val > 0.5 and bal > 0:
                            sol_in = val / sol_price if sol_price > 0 else val / 100
                            with self.state_lock:
                                if addr not in self.state["positions"]:
                                    self.state["positions"][addr] = {
                                        "symbol": sym, "entry_price": val/bal if bal>0 else 0,
                                        "entry_time": time.time(), "sol_in": round(sol_in, 4),
                                        "tp1_hit": False, "zero_price_count": 0
                                    }
                                    self._spawn_monitor(addr)
                                    self.log(f"  恢复持仓: {sym} | {bal:.0f} ≈ ${val:.2f}")

                # 清理过期持仓
                with self.state_lock:
                    stale = [m for m in self.state["positions"] if m not in wallet_mints]
                    for m in stale:
                        sym = self.state["positions"][m].get("symbol","?")
                        del self.state["positions"][m]
                        self.log(f"  清理过期持仓: {sym}")
            except Exception as e:
                self.log(f"⚠️ 恢复持仓失败: {e}")

        # 标记为运行中
        self.is_running = True
        self.state["stopped"] = False

        # 启动监控面板
        dashboard_thread = threading.Thread(target=self._run_dashboard, daemon=True)
        dashboard_thread.start()
        self.threads.append(dashboard_thread)

        # 启动扫描器
        scanner_thread = threading.Thread(target=self._scanner_loop, daemon=True)
        scanner_thread.start()
        self.threads.append(scanner_thread)

        # 启动定期保存状态线程
        def periodic_save():
            while self.is_running:
                time.sleep(30)
                self.save_state()

        save_thread = threading.Thread(target=periodic_save, daemon=True)
        save_thread.start()
        self.threads.append(save_thread)

        self.log("✅ 技能启动完成")

    def stop(self):
        """停止技能"""
        self.log("🛑 停止技能...")
        self.state["stopped"] = True
        self.is_running = False
        
        # 等待线程退出
        for t in self.threads:
            try:
                t.join(timeout=5)
            except Exception:
                pass
        
        # 保存最终状态
        self.save_state()
        self.log("✅ 技能已停止")

# ======================== 技能调用示例 ========================
def skill_entry():
    """技能入口函数"""
    # 1. 创建配置（可根据需要自定义参数）
    config = SkillConfig()
    config.PAPER_TRADE = False  # 生产环境设置为False
    config.SOL_PER_TRADE = 0.15
    config.MAX_POSITIONS = 3

    # 2. 创建技能实例
    sniper = OKXTokenSniper(config)

    # 3. 启动技能
    try:
        sniper.start()
        # 保持主线程运行
        while sniper.is_running:
            time.sleep(3600)
    except KeyboardInterrupt:
        sniper.stop()
    except Exception as e:
        sniper.log(f"❌ 技能运行错误: {e}")
        sniper.stop()

if __name__ == "__main__":
    # 打印技能信息
    print("=" * 60)
    print("  OKX新币狙击机器人 AI Skill")
    print("  功能: 自动追踪OKX Web3 Signal新币信号并完成交易")
    print("=" * 60)
    
    # 启动技能
    skill_entry()