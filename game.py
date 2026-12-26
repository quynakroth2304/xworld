import argparse
import getpass
import json
import logging
import math
import os
import random
import re
import ssl
import sqlite3
import threading
import time
from collections import Counter, deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pytz
import requests
import websocket

USER_ID = os.environ.get("ESCAPE_USER_ID", "4456176")
SECRET_KEY = os.environ.get("ESCAPE_SECRET_KEY", "")

# Tùy chọn mặc định khi chạy bot (để None nếu muốn chọn/nhập tay lúc khởi động):
BET_AMOUNT = 20    # Ví dụ: 0.1
ASSET_TYPE =  "BUILD" # "BUILD" | "USDT" | "XWORLD"
AI_TO_FOLLOW = "arbiter"
AI_SKIP_AUTO_MODE = True  # If legacy AIs skip, use live WS psychology fallback at up to 0.5x.
AI_SKIP_FALLBACK_COUNTDOWN_S = 13.5
OBSERVE_FIRST_SECONDS = 30.0
MIN_DECISION_WINDOW_S = 14.0
LOCK_BUFFER_COUNTDOWN_S = 10.8
MIN_SAMPLE_PLAYERS = 10
FINAL_LATE_SHOCK_WINDOW_S = 18.0
STOP_LOSS = 0.0         # Dừng bot nếu số dư <= STOP_LOSS (0.0 = tắt)
CAPITAL_PRESERVATION_THRESHOLD = -10.0 # Ngưỡng lỗ: nếu != 0 chuẩn hóa thành -abs(value); 0.0 = tắt
WS_STATS_STALE_AFTER_S = 5.0
WS_STATS_RESUBSCRIBE_INTERVAL_S = 15.0

# =================================================================
# ===== CÁC HẰNG SỐ VÀ CONFIG TỪ BUMX.PY =====
# =================================================================
tz = pytz.timezone("Asia/Ho_Chi_Minh")
DATA_DIR = os.path.abspath(os.environ.get("ESCAPE_DATA_DIR", "."))
os.makedirs(DATA_DIR, exist_ok=True)
DATABASE_PATH = os.path.join(DATA_DIR, "escape_master.db")

# Thiết lập logger cho bot game
logger = logging.getLogger("escape_vip_ai_merged")
logger.setLevel(logging.INFO)
logger.addHandler(
    logging.FileHandler(
        os.path.join(DATA_DIR, "escape_vip_ai_merged.log"),
        encoding="utf-8",
    )
)

BET_API_URL = "https://api.escapemaster.net/escape_game/bet"
ENTER_ROOM_API_URL = "https://api.escapemaster.net/escape_game/enter_room"
WS_URL = "wss://api.escapemaster.net/escape_master/ws"
WALLET_API_URL = "https://wallet.3games.io/api/wallet/user_asset"
USER_REGIST_URL = "https://user.3games.io/user/regist?is_cwallet=1&is_mission_setting=true&version="

# HTTP Session cho bot game
HTTP = requests.Session()
try:
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    adapter = HTTPAdapter(
        pool_connections=20, pool_maxsize=50,
        max_retries=Retry(total=3, backoff_factor=0.2,
                          status_forcelist=(500, 502, 503, 504))
    )
    HTTP.mount("https://", adapter)
    HTTP.mount("http://", adapter)
except Exception:
    pass

ROOM_NAMES = {
    1: "📦 Nhà kho", 2: "🪑 Phòng họp", 3: "👔 Phòng giám đốc", 4: "💬 Phòng trò chuyện",
    5: "🎥 Phòng giám sát", 6: "🏢 Văn phòng", 7: "💰 Phòng tài vụ", 8: "👥 Phòng nhân sự"
}
ROOM_ORDER = [1, 2, 3, 4, 5, 6, 7, 8]
room_names_to_id = {name: num for num, name in ROOM_NAMES.items()}
room_names_map_str = {str(num): name for num, name in ROOM_NAMES.items()} 
room_ids_map_str = {name: str(num) for num, name in ROOM_NAMES.items()} 
CURRENCY_UNITS = ["BUILD", "USDT", "XWORLD"]
_num_re = re.compile(r"-?\d+[\d,]*\.?\d*")

# =================================================================
# ===== CÁC LỚP AI VÀ LOGIC TỪ BUMX.PY =====
# =================================================================

class PatternDetector:
    def __init__(self):
        self.pattern_memory = deque(maxlen=100)

    def detect_patterns(self, killer_history):
        if len(killer_history) < 10:
            return {}
        patterns = {
            'alternating': self._detect_alternating(killer_history),
            'clustering': self._detect_clustering(killer_history),
            'cycles': self._detect_cycles(killer_history),
            'avoidance': self._detect_avoidance(killer_history),
            'low_volatility': self._detect_low_volatility(killer_history)
        }
        return patterns

    def _detect_alternating(self, history):
        recent = [h['room'] for h in history[-10:]]
        alternating_score = 0
        for i in range(1, len(recent)):
            if recent[i] != recent[i-1]:
                alternating_score += 1
        return alternating_score / (len(recent) - 1) if len(recent) > 1 else 0

    def _detect_clustering(self, history):
        recent = [h['room'] for h in history[-15:]]
        room_counts = Counter(recent)
        total = len(recent)
        clustering_score = sum((count / total) ** 2 for count in room_counts.values())
        return clustering_score

    def _detect_cycles(self, history):
        recent = [h['room'] for h in history[-20:]]
        best_cycle_score = 0
        best_cycle_length = 0
        for cycle_len in range(2, 9):
            if len(recent) < cycle_len * 2:
                continue
            matches = 0
            comparisons = 0
            for i in range(cycle_len, len(recent)):
                if recent[i] == recent[i - cycle_len]:
                    matches += 1
                comparisons += 1
            if comparisons > 0:
                cycle_score = matches / comparisons
                if cycle_score > best_cycle_score:
                    best_cycle_score = cycle_score
                    best_cycle_length = cycle_len
        return {'score': best_cycle_score, 'length': best_cycle_length}

    def _detect_avoidance(self, history):
        recent = [h['room'] for h in history[-20:]]
        room_counts = Counter(recent)
        avoidance_scores = {}
        for room_name in ROOM_NAMES.values():
            expected = len(recent) / 8
            actual = room_counts.get(room_name, 0)
            avoidance_scores[room_name] = (expected - actual) / expected if expected > 0 else 0
        return avoidance_scores

    def _detect_low_volatility(self, history):
        recent = [h['room'] for h in history[-20:]]
        room_counts = Counter(recent)
        volatility = np.std(list(room_counts.values()))
        return 1 / (volatility + 1)

class LegacyHistoryFeatureModel:
    def __init__(self):
        self.models = {}
        self.scaler = None
        self.is_trained = False
        self._ml_load_attempted = False
        self._ml_available = False
        self.pattern_detector = PatternDetector()
        self.win_history = {room: deque(maxlen=50) for room in ROOM_NAMES.values()}

    def _ensure_ml_backend(self) -> bool:
        """Legacy ML disabled; this class is not used by the live decision path."""
        self._ml_load_attempted = True
        self._ml_available = False
        return False

    def extract_features(self, room_state_data, rates_10, rates_100, trends, killer_history, current_time):
        features = []
        history_counts = Counter(
            item.get("room") for item in killer_history
            if item.get("room") in ROOM_NAMES.values()
        )
        history_games = len(killer_history)
        for i in ROOM_ORDER:
            room_name = ROOM_NAMES[i]
            features.extend([
                rates_10.get(room_name, 100),
                rates_100.get(room_name, 100),
                trends.get(room_name, (0, False, 0))[0],
                0,
                0,
                0,
                0,
            ])
        
        # Không dùng giờ/phút tuyệt đối: tránh overfit theo ~100 ván trong <2 giờ.
        recent_10 = [h['room'] for h in killer_history[-10:] if h.get('room') in ROOM_NAMES.values()]
        entropy = 0.0
        if recent_10:
            counts = Counter(recent_10)
            probs = [c / len(recent_10) for c in counts.values()]
            entropy = -sum(p * math.log(p) for p in probs if p > 0) / math.log(8)
        features.append(entropy)
        repeats = sum(
            1 for i in range(1, len(recent_10))
            if recent_10[i] == recent_10[i - 1]
        )
        features.append(repeats)
        switch_rate = (
            sum(1 for i in range(1, len(recent_10)) if recent_10[i] != recent_10[i - 1])
            / max(1, len(recent_10) - 1)
        )
        features.append(switch_rate)
        
        if len(killer_history) >= 5:
            recent_kills = [h['room'] for h in killer_history[-5:]]
            for room_name in ROOM_NAMES.values():
                features.append(recent_kills.count(room_name))
        else:
            features.extend([0] * 8)
            
        if killer_history:
            last_room = killer_history[-1]['room']
            streak_count = 0
            for h in reversed(killer_history):
                if h['room'] == last_room:
                    streak_count += 1
                else:
                    break
            features.append(streak_count)
        else:
            features.append(0)
            
        if len(killer_history) >= 10:
            room_counts = Counter([h['room'] for h in killer_history[-10:]])
            volatility = np.std(list(room_counts.values()))
            features.append(volatility)
        else:
            features.append(0)
            
        for room_name in ROOM_NAMES.values():
            kills = history_counts.get(room_name, 0)
            win_rate = (history_games - kills) / history_games if history_games else 0.5
            features.append(win_rate)
            
        return np.array(features).reshape(1, -1)

    def train_models(self, training_data, room_state_data): # Thêm room_state_data
        if len(training_data) < 50:
            logger.warning("Not enough data to train AI models (< 50).")
            return False
        if not self._ensure_ml_backend():
            return False
        try:
            X = []
            y = []
            room_name_list = list(ROOM_NAMES.values())
            for data in training_data:
                features = self.extract_features(
                    room_state_data, # Dùng room_state_data hiện tại
                    data['rates_10'], data['rates_100'], data['trends'],
                    data['history'], data['timestamp']
                )
                X.append(features.flatten())
                y.append(room_name_list.index(data['actual_room']))
            
            X = np.array(X)
            y = np.array(y)
            X_scaled = self.scaler.fit_transform(X)
            
            for name, model in self.models.items():
                try:
                    model.fit(X_scaled, y)
                except Exception as e:
                    logger.error(f"Error training model {name}: {e}")
            
            self.is_trained = True
            logger.info("AI models trained successfully.")
            return True
        except Exception as e:
            logger.error(f"Failed to prepare training data: {e}")
            return False

    def predict_advanced(self, room_state_data, rates_10, rates_100, trends, killer_history):
        if not self.is_trained:
            return self.fallback_prediction(room_state_data, rates_10, rates_100, trends)
        
        current_time = datetime.now(tz)
        features = self.extract_features(room_state_data, rates_10, rates_100, trends, killer_history, current_time)
        features_scaled = self.scaler.transform(features)
        
        predictions = {}
        confidences = {}
        room_name_list = list(ROOM_NAMES.values())

        for name, model in self.models.items():
            try:
                pred_proba = model.predict_proba(features_scaled)[0]
                pred_class = np.argmax(pred_proba)
                confidence = np.max(pred_proba)
                room_name = room_name_list[pred_class]
                predictions[name] = room_name
                confidences[name] = confidence
            except Exception as e:
                logger.error(f"Error in {name} prediction: {e}")

        room_votes = {}
        for model_name, room in predictions.items():
            weight = confidences.get(model_name, 0.1)
            hist_win_rate = sum(self.win_history.get(room, [])) / len(self.win_history.get(room, [1])) if self.win_history.get(room) else 1.0
            room_votes[room] = room_votes.get(room, 0) + weight * hist_win_rate
            
        if room_votes:
            best_room = max(room_votes, key=room_votes.get)
            total_votes = sum(room_votes.values())
            confidence = (room_votes[best_room] / total_votes) if total_votes > 0 else 0
            return best_room, confidence, predictions
        
        return self.fallback_prediction(room_state_data, rates_10, rates_100, trends)

    def fallback_prediction(self, room_state_data, rates_10, rates_100, trends):
        room_scores = {}
        total_players = sum(
            max(0, int(v.get("players", 0) or 0))
            for v in room_state_data.values()
        )
        total_bet = sum(
            max(0.0, float(v.get("bet", 0.0) or 0.0))
            for v in room_state_data.values()
        )
        for room_name in ROOM_NAMES.values():
            base_score = (rates_10.get(room_name, 100) * 0.4 + rates_100.get(room_name, 100) * 0.6)
            trend_data = trends.get(room_name, (0, False, 0))
            trend_diff, _, _ = trend_data
            if trend_diff > 0.1:
                base_score -= (trend_diff * 20)
            
            rid = room_names_to_id.get(room_name)
            if rid:
                state = room_state_data.get(rid, {})
                players = state.get("players", 0)
                room_bet = float(state.get("bet", 0) or 0)
                avg_bet = room_bet / players if players > 0 else 0
                influx = state.get("player_influx", 0)
                player_share = players / max(1, total_players)
                bet_share = room_bet / max(1e-9, total_bet)
                divergence = bet_share - player_share
                bet_influx = float(state.get("bet_influx", 0.0) or 0.0)
                normalized_influx = influx / max(1, total_players)
                base_score -= max(0.0, divergence) * 12.0
                base_score -= min(10.0, bet_share * 12.0)
                base_score += (player_share - bet_influx / max(1e-9, total_bet)) * 4.0
                base_score -= normalized_influx * 2.0
            
            hist_win_rate = sum(self.win_history.get(room_name, [])) / len(self.win_history.get(room_name, [1])) if self.win_history.get(room_name) else 1.0
            base_score *= hist_win_rate
            room_scores[room_name] = base_score
            
        best_room = max(room_scores, key=room_scores.get)
        total_score = sum(room_scores.values())
        confidence = (room_scores[best_room] / total_score) if total_score > 0 else 0
        return best_room, confidence, {"fallback": best_room}

    def update_win_history(self, room, is_win):
        if room in self.win_history:
            self.win_history[room].append(1 if is_win else 0)
        else:
            logger.warning(f"Attempted to update win history for unknown room: {room}")

# =================================================================
# ===== LỚP BOT GAME (CHỨA TOÀN BỘ LOGIC BUMX.PY) =====
# =================================================================

class PsychologyBehaviorAI:
    """Recommend a safer live room when WS crowd signals flag the current AI choice."""

    SAFE_ROOM_RISK_LIMIT = 25.0
    MIN_RISK_IMPROVEMENT = 5.0

    def select_lowest_risk_room(self, audit: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        findings = audit.get("psychology_findings") or {}
        if not audit.get("room_switch_eligible"):
            return None
        risk_scores = {
            int(room_id): float(score)
            for room_id, score in (findings.get("room_risk_scores") or {}).items()
        }
        if not risk_scores:
            return None
        current_room_id = audit.get("ai_candidate_room_id")
        if current_room_id not in risk_scores:
            current_room_id = max(risk_scores, key=risk_scores.get)
        issue_id = int(audit.get("issue_id") or 0)
        target_room_id, target_risk = min(
            risk_scores.items(),
            key=lambda item: (
                item[1],
                (item[0] - (issue_id % len(ROOM_ORDER)) - 1) % len(ROOM_ORDER),
            ),
        )
        return {
            "from_room_id": current_room_id,
            "from_risk_score": risk_scores[current_room_id],
            "to_room_id": target_room_id,
            "to_risk_score": target_risk,
            "mode": "AI_SKIP_AUTO",
        }

    def recommend_room_switch(self, audit: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        findings = audit.get("psychology_findings") or {}
        if not findings.get("ws_behavior_flags") or not audit.get("room_switch_eligible"):
            return None

        current_room_id = audit.get("ai_candidate_room_id")
        risk_scores = {
            int(room_id): float(score)
            for room_id, score in (findings.get("room_risk_scores") or {}).items()
        }
        if not risk_scores:
            return None

        if current_room_id not in risk_scores:
            current_room_id = max(risk_scores, key=risk_scores.get)
        current_risk = risk_scores[current_room_id]
        safer_rooms = [
            (room_id, score)
            for room_id, score in risk_scores.items()
            if room_id != current_room_id
            and score <= self.SAFE_ROOM_RISK_LIMIT
            and current_risk - score >= self.MIN_RISK_IMPROVEMENT
        ]
        if not safer_rooms:
            return None

        issue_id = int(audit.get("issue_id") or 0)
        target_room_id, target_risk = min(
            safer_rooms,
            key=lambda item: (
                item[1],
                (item[0] - (issue_id % len(ROOM_ORDER)) - 1) % len(ROOM_ORDER),
            ),
        )
        return {
            "from_room_id": current_room_id,
            "from_risk_score": current_risk,
            "to_room_id": target_room_id,
            "to_risk_score": target_risk,
        }


class HouseBiasTracker:
    """Conservative Bayesian tracker for empirical house-targeting hypotheses."""

    BASE_RATE = 0.125
    PRIOR_STRENGTH = 20.0
    VECTOR_KEYS = (
        "top1_bet", "top2_bet", "top1_players", "whale",
        "fomo", "thin", "late_snipe", "last_killed", "self_room",
    )

    def __init__(self):
        self.stats = {
            key: {"hits": 0, "trials": 0, "sum_expected": 0.0, "sum_var": 0.0}
            for key in self.VECTOR_KEYS
        }

    def observe(self, snapshot: Dict[str, Any], killed_room_id: int) -> None:
        metrics = snapshot.get("room_metrics") or {}
        top_bet = sorted(ROOM_ORDER, key=lambda r: float(metrics.get(r, {}).get("bet_share", 0.0)), reverse=True)
        top_players = sorted(ROOM_ORDER, key=lambda r: float(metrics.get(r, {}).get("player_share", 0.0)), reverse=True)
        for key in self.VECTOR_KEYS:
            trials = self.stats[key]["trials"]
            expected = self._expected_for(key, metrics, top_bet, top_players)
            hit = 0
            if key == "top1_bet":
                hit = int(killed_room_id == top_bet[0])
            elif key == "top2_bet":
                hit = int(killed_room_id in top_bet[:2])
            elif key == "top1_players":
                hit = int(killed_room_id == top_players[0])
            else:
                hit = int(bool(metrics.get(killed_room_id, {}).get(
                    {"whale": "is_whale", "fomo": "is_fomo", "thin": "is_thin",
                     "late_snipe": "is_late_snipe", "last_killed": "is_last_killed",
                     "self_room": "is_self_room"}[key], False
                )))
            self.stats[key]["hits"] += hit
            self.stats[key]["trials"] += 1
            self.stats[key]["sum_expected"] += expected
            self.stats[key]["sum_var"] += expected * (1.0 - expected)

    def _expected_for(self, key, metrics, top_bet, top_players):
        if key == "top1_bet":
            return self.BASE_RATE
        if key == "top2_bet":
            return 0.250
        if key in ("whale", "fomo", "thin", "late_snipe", "last_killed", "self_room"):
            flag = {
                "whale": "is_whale", "fomo": "is_fomo", "thin": "is_thin",
                "late_snipe": "is_late_snipe", "last_killed": "is_last_killed",
                "self_room": "is_self_room",
            }[key]
            return sum(1 for rid in ROOM_ORDER if metrics.get(rid, {}).get(flag)) / 8.0
        if key == "top1_players":
            return self.BASE_RATE
        return self.BASE_RATE

    def audit(self) -> Dict[str, Any]:
        vectors = {}
        base_weights = {
            key: 1.0 for key in ("liability", "whale", "crowd", "trap_thin", "late_flow")
        }
        vector_targets = {
            "top1_bet": "liability", "top2_bet": "liability",
            "whale": "whale", "top1_players": "crowd", "fomo": "crowd",
            "last_killed": "crowd", "thin": "trap_thin",
            "late_snipe": "late_flow", "self_room": "liability",
        }
        for key in self.VECTOR_KEYS:
            s = self.stats[key]
            n = s["trials"]
            if n == 0:
                expected = self.BASE_RATE
            elif key == "top2_bet":
                expected = 0.250
            else:
                expected = s["sum_expected"] / n
            posterior = (
                (s["hits"] + self.PRIOR_STRENGTH * expected)
                / max(1, n + self.PRIOR_STRENGTH)
            )
            lift = posterior / max(expected, 1e-6)
            z = (
                (s["hits"] - s["sum_expected"])
                / max(math.sqrt(max(s["sum_var"], 1e-9)), 1e-9)
                if n else 0.0
            )
            vectors[key] = {
                "hits": s["hits"], "trials": n, "expected_rate": round(expected, 6),
                "posterior_rate": round(posterior, 6), "lift": round(lift, 4),
                "z_stat": round(z, 4),
            }
            if n >= 25:
                if z >= 1.65 and lift >= 1.25:
                    target = vector_targets.get(key)
                    if target:
                        base_weights[target] = max(base_weights[target], 1.0 + min(1.2, (z * lift) / 10.0))

        total = sum(base_weights.values())
        weights = {key: value / total for key, value in base_weights.items()}
        max_z = max((abs(v["z_stat"]) for v in vectors.values()), default=0.0)
        sample_size = max((v["trials"] for v in vectors.values()), default=0)
        if sample_size < 25 or max_z < 1.65:
            hypothesis = "LIKELY_RANDOM_UNIFORM"
        elif vectors["top1_bet"]["z_stat"] >= 1.65:
            hypothesis = "SUSPECTED_POOL_HUNTING"
        elif vectors["whale"]["z_stat"] >= 1.65:
            hypothesis = "SUSPECTED_WHALE_HUNTING"
        elif vectors["fomo"]["z_stat"] >= 1.65 or vectors["top1_players"]["z_stat"] >= 1.65:
            hypothesis = "SUSPECTED_CROWD_HUNTING"
        elif vectors["self_room"]["z_stat"] >= 1.65:
            hypothesis = "SUSPECTED_SELF_TARGETING"
        else:
            hypothesis = "MIXED_ADVERSARIAL"
        edge_confidence = (
            min(1.0, max_z / 3.0) if hypothesis != "LIKELY_RANDOM_UNIFORM"
            else 0.15
        )
        return {
            "regime_hypothesis": hypothesis,
            "sample_size": sample_size,
            "edge_confidence": round(edge_confidence, 3),
            "weights": weights,
            "vectors": vectors,
        }


class CrowdAndHouseIntelligenceEngine:
    """Combines crowd, flow, self-footprint and house-adversarial room metrics."""

    def __init__(self, bot):
        self.bot = bot

    def analyze_room(self, rid: int, metric: Dict[str, Any], tick_history: deque,
                     base_bet: float, stake_mult: float = 1.0) -> Dict[str, Any]:
        players = int(metric.get("players", 0) or 0)
        bet = float(metric.get("bet", 0.0) or 0.0)
        avg_bet = float(metric.get("avg_bet", 0.0) or 0.0)
        player_share = float(metric.get("player_share", 0.0) or 0.0)
        bet_share = float(metric.get("bet_share", 0.0) or 0.0)
        divergence = float(metric.get("divergence", 0.0) or 0.0)
        z = float(metric.get("whale_zscore_robust", metric.get("whale_zscore", 0.0)) or 0.0)
        projected_room_bet = bet + base_bet * stake_mult
        projected_room_share = (base_bet * stake_mult) / max(1e-9, projected_room_bet)
        projected_avg_ratio = (base_bet * stake_mult) / max(1e-9, avg_bet)

        tags = []
        total_players = max(0, int(self.bot.ws_total_players))
        if players == 0 or bet <= 0:
            tags.append("EMPTY_OR_DUST_ROOM")
        elif bet_share < 0.02 and total_players >= 12:
            tags.append("EMPTY_OR_DUST_ROOM")
        if divergence >= 0.08 and z >= 1.8:
            tags.append("WHALE")
        if player_share >= 0.20:
            tags.append("FOMO")
        if rid == self.bot.last_killed_room and (player_share >= 0.20 or bet_share >= 0.20):
            tags.append("POST_KILL")
        if int(metric.get("rounds_since_kill", 0) or 0) >= 18 and (
            player_share >= 0.20 or bet_share >= 0.20
        ):
            tags.append("OVERDUE_MAGNET")
        bet_influx = float(metric.get("bet_influx", 0.0) or 0.0)
        if bet_influx <= -max(1.0, bet * 0.15):
            tags.append("BAIT_SWITCH")
        if bet_influx >= max(1.0, bet * 0.15):
            tags.append("LATE_SNIPE")
        if players == 0 or bet <= 0 or projected_room_share >= 0.40:
            tags.append("SELF_SOLO_TARGET")
        elif projected_room_share >= 0.20 or (projected_avg_ratio >= 3.0 and players <= 4):
            tags.append("SELF_WHALE_RISK")
        if projected_room_share >= 0.15:
            tags.append("HIGH_SELF_FOOTPRINT")

        with self.bot._state_lock:
            recent = sum(
                1 for rec in list(self.bot.bet_history)[-6:]
                if int(rec.get("room", -1)) == rid
            ) if hasattr(self.bot, "bet_history") else 0
        if recent >= 2:
            tags.append("REPEAT_ROOM")

        flow_risk = min(35.0, abs(bet_influx) / max(1.0, bet) * 35.0)
        psych_risk = 0.0
        if "FOMO" in tags:
            psych_risk += 18.0
        if "WHALE" in tags:
            psych_risk += 20.0
        if "POST_KILL" in tags or "OVERDUE_MAGNET" in tags:
            psych_risk += 12.0
        if "BAIT_SWITCH" in tags or "LATE_SNIPE" in tags:
            psych_risk += 15.0
        self_risk = 0.0
        if "SELF_SOLO_TARGET" in tags:
            self_risk += 40.0
        if "SELF_WHALE_RISK" in tags:
            self_risk += 25.0
        if "REPEAT_ROOM" in tags:
            self_risk += 8.0

        composite = min(95.0, flow_risk + psych_risk + self_risk)
        if "EMPTY_OR_DUST_ROOM" in tags or "SELF_SOLO_TARGET" in tags:
            composite = max(composite, 50.0)
        return {
            "house_risk_score": round(min(95.0, psych_risk + flow_risk), 1),
            "psych_risk_score": round(psych_risk, 1),
            "flow_risk_score": round(flow_risk, 1),
            "self_footprint_score": round(self_risk, 1),
            "composite_risk_score": round(composite, 1),
            "projected_room_share": round(projected_room_share, 4),
            "bet_share_jump": float(metric.get("bet_share_jump", 0.0) or 0.0),
            "late_money_ratio": float(metric.get("late_money_ratio", 0.0) or 0.0),
            "projected_avg_ratio": round(projected_avg_ratio, 4),
            "recent_self_bets": recent,
            "bet_pullback": bool(float(metric.get("bet_influx", 0.0) or 0.0) < 0),
            "tags": tags,
        }


class HousePsychologyAI:
    def __init__(self, bot):
        self.bot = bot

    def analyze(self, bias_audit):
        session_elapsed_min = max(
            0.0, (time.time() - self.bot.session_start_ts) / 60.0
        )
        with self.bot._state_lock:
            per_room = {
                rid: dict(metric)
                for rid, metric in self.bot._last_room_metrics.get("per_room", {}).items()
            }
        weights = bias_audit.get("weights", {})
        room_risk = {}
        for rid in ROOM_ORDER:
            m = per_room.get(rid, {})
            tags = set(m.get("tags", []))
            v_liability = min(100.0, float(m.get("bet_share", 0.0)) * 250.0)
            v_whale = 100.0 if "WHALE" in tags else 0.0
            v_crowd = min(100.0, float(m.get("player_share", 0.0)) * 250.0 +
                          (25.0 if tags.intersection({"FOMO", "OVERDUE_MAGNET"}) else 0))
            v_thin = 100.0 if tags.intersection({"EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET"}) else 0.0
            v_late = 100.0 if tags.intersection({"BAIT_SWITCH", "LATE_SNIPE"}) else 0.0
            score = (weights.get("liability", .2) * v_liability
                     + weights.get("whale", .2) * v_whale
                     + weights.get("crowd", .2) * v_crowd
                     + weights.get("trap_thin", .2) * v_thin
                     + weights.get("late_flow", .2) * v_late)
            room_risk[rid] = round(min(95.0, score), 1)
            m["adversarial_vectors"] = {
                "v_liability": round(v_liability, 1), "v_whale": round(v_whale, 1),
                "v_crowd": round(v_crowd, 1), "v_trap_thin": round(v_thin, 1),
                "v_late_flow": round(v_late, 1)
            }
        threat = max(room_risk.values(), default=0.0)
        hypothesis = bias_audit.get("regime_hypothesis", "LIKELY_RANDOM_UNIFORM")
        shady = hypothesis != "LIKELY_RANDOM_UNIFORM" and bias_audit.get("sample_size", 0) >= 25
        verdict = ("SHADY_ANOMALY_SKIP" if shady else
                   "HOUSE_TRAP_SKIP" if threat >= 65 else
                   "CAUTION" if threat >= 40 else
                   "SAFE_TO_ENGAGE" if bias_audit.get("edge_confidence", 0) > .20 else "OBSERVE")
        avoid = [rid for rid, value in room_risk.items() if value >= 55]
        preferred = [rid for rid, value in sorted(room_risk.items(), key=lambda item: item[1])
                     if rid not in avoid and "EMPTY_OR_DUST_ROOM" not in per_room.get(rid, {}).get("tags", [])][:3]
        return {
            "verdict": verdict, "house_room_risk": room_risk,
            "house_round_threat_score": round(min(95.0, threat), 1),
            "preferred_safe_rooms": preferred, "avoid_rooms": avoid,
            "max_allowed_mult": .25 if shady else .50,
            "expected_drag_audit": {
                "implied_house_edge_estimate": "Không có dữ liệu payout đủ; giả định có phí/biên trò chơi.",
                "exposure_time_penalty": min(30.0, self.bot.total_rounds_played * .5
                    + session_elapsed_min * .25)
            },
            "retention_trap_signals": [
                tag for tag, active in (
                    ("SWEET_BAIT_DETECTED", self.bot.win_streak >= 3),
                    ("HYPER_SPEED_PRESSURE", len(self.bot.bet_history) >= 5 and
                     session_elapsed_min < 1),
                    ("SELF_TARGET_ALERT", any(
                        "SELF_SOLO_TARGET" in metric.get("tags", [])
                        for metric in per_room.values()
                    )),
                ) if active
            ],
            "shady_house_risk": shady,
            "house_bias_audit": bias_audit,
            "house_thesis": ("Bằng chứng Bayes bất thường; ưu tiên né." if shady
                             else "Không kết luận thao túng nếu chưa đủ bằng chứng; xếp hạng theo rủi ro live.")
        }


class GamblerPsychologyAI:
    def __init__(self, bot):
        self.bot = bot

    def analyze(self):
        with self.bot._state_lock:
            metrics = {
                rid: dict(metric)
                for rid, metric in self.bot._last_room_metrics.get("per_room", {}).items()
            }
        room_risk = {}
        for rid in ROOM_ORDER:
            m = metrics.get(rid, {})
            tags = set(m.get("tags", []))
            score = 0.0
            if "OVERDUE_MAGNET" in tags:
                score += 30
            if "FOMO" in tags:
                score += 20
            if "POST_KILL" in tags:
                score += 20
            if m.get("divergence", 0) <= -.05 and m.get("player_influx", 0) > 0:
                score += 15
            if "BAIT_SWITCH" in tags or "LATE_SNIPE" in tags:
                score += 15
            room_risk[rid] = min(95.0, score)
        crowd_tilt = max(room_risk.values(), default=0.0)
        starting = self.bot.starting_balance or 0.0
        balance = self.bot.current_balance if self.bot.current_balance is not None else starting
        drawdown = max(0.0, ((self.bot.peak_balance or balance) - balance) /
                       max(1e-9, self.bot.peak_balance or balance) * 100.0)
        elapsed = max(0.0, (time.time() - getattr(self.bot, "session_start_ts", time.time())) / 60.0)
        if ((self.bot.max_rounds > 0 and self.bot.total_rounds_played >= self.bot.max_rounds)
                or (self.bot.max_session_minutes > 0 and elapsed >= self.bot.max_session_minutes)
                or (self.bot.take_profit > 0 and self.bot.total_profit >= self.bot.take_profit)
                or (self.bot.capital_preservation_threshold < 0 and
                    self.bot.total_profit <= self.bot.capital_preservation_threshold)
                or (self.bot.stop_loss > 0 and balance <= self.bot.stop_loss)):
            stage = "STAGE_4_EXHAUSTION_STOP"
        elif drawdown >= 18.0 or self.bot.max_lose_streak >= 4:
            stage = "STAGE_3_DESPERATION"
        elif self.bot.lose_streak >= 2 or drawdown >= 5.0:
            stage = "STAGE_2_LOSS_CHASING"
        elif self.bot.win_streak >= 3 or (starting > 0 and self.bot.total_profit / starting > .15):
            stage = "STAGE_1_EUPHORIA_WIN"
        else:
            stage = "STAGE_0_DISCIPLINED"
        history = list(self.bot.bet_history)
        wins = [float(r.get("delta", 0)) for r in history
                if r.get("placed") and isinstance(r.get("delta"), (int, float)) and r["delta"] > 0]
        losses = [abs(float(r["delta"])) for r in history
                  if r.get("placed") and isinstance(r.get("delta"), (int, float)) and r["delta"] < 0]
        state = {
            "slippage_stage": stage, "largest_win": max(wins, default=0.0),
            "total_wins_amount": sum(wins), "total_losses_amount": sum(losses),
            "total_turnover": sum(float(r.get("amount", 0)) for r in history if r.get("placed")),
            "net_profit_pct": (self.bot.total_profit / starting * 100) if starting else 0.0,
            "drawdown_pct": drawdown,
            "near_miss_count": getattr(self.bot, "near_miss_count", 0),
            "house_money_risk": stage == "STAGE_1_EUPHORIA_WIN",
            "cooldown_rounds_remaining": self.bot.cooldown_rounds_remaining,
            "session_elapsed_min": elapsed, "rounds_played": self.bot.total_rounds_played
        }
        verdict = ("SESSION_STOP" if stage == "STAGE_4_EXHAUSTION_STOP" else
                   "TILT_TRAP_SKIP" if stage == "STAGE_3_DESPERATION" or crowd_tilt >= 75 else
                   "SELF_COOLDOWN" if stage == "STAGE_2_LOSS_CHASING" else
                   "FOMO_CAUTION" if crowd_tilt >= 45 or stage == "STAGE_1_EUPHORIA_WIN" else
                   "CALM_CROWD")
        return {"verdict": verdict, "gambler_room_risk": room_risk,
                "crowd_tilt_score": round(crowd_tilt, 1),
                "self_gambler_state": state,
                "gambler_thesis": stage.replace("_", " ")}


class SkipPsychologyAI:
    def __init__(self, bot):
        self.bot = bot

    def analyze(self, house, gambler, phase):
        rows = []
        with self.bot._state_lock:
            if self.bot.ws_tick_count > self.bot._skip_last_ws_tick_count:
                self.bot._skip_scan_count += 1
                self.bot._skip_last_ws_tick_count = self.bot.ws_tick_count
            metrics = {
                rid: dict(metric)
                for rid, metric in self.bot._last_room_metrics.get("per_room", {}).items()
            }
        for rid in ROOM_ORDER:
            m = metrics.get(rid, {})
            tags = set(m.get("tags", []))
            score = min(95.0,
                .45 * house["house_room_risk"].get(rid, 0)
                + .25 * gambler["gambler_room_risk"].get(rid, 0)
                + .20 * m.get("self_footprint_score", 0)
                + .10 * m.get("flow_risk_score", 0))
            if tags.intersection({"EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET"}):
                score = max(50.0, score)
            scan = self.bot._ai_skip_scan_states.setdefault(rid, {})
            ema = .72 * scan.get("ema_risk_score", score) + .28 * score
            good = score <= 45 and not tags.intersection({
                "EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET", "SELF_WHALE_RISK",
                "WHALE", "FOMO", "POST_KILL", "BAIT_SWITCH", "LATE_SNIPE"})
            scan.update({"ema_risk_score": ema, "risk_delta_prev": score - scan.get("prev_risk", score),
                         "risk_slope": score - scan.get("baseline_risk", score),
                         "prev_risk": score,
                         "good_streak": scan.get("good_streak", 0) + 1 if good else 0,
                         "baseline_risk": scan.get("baseline_risk", score)})
            heating = scan["risk_delta_prev"] > 0 and scan["risk_slope"] > 0
            if heating:
                tags.add("HEATING")
                good = False
                scan["good_streak"] = 0
            elif scan["risk_delta_prev"] < 0 or scan["risk_slope"] < 0:
                tags.add("COOLING")
            rows.append({"room_id": rid, "effective_risk": round(.65 * score + .35 * ema, 1),
                         "composite_risk_score": round(score, 1),
                         "house_risk_score": m.get("house_risk_score", 0.0),
                         "psych_risk_score": m.get("psych_risk_score", 0.0),
                         "flow_risk_score": m.get("flow_risk_score", 0.0),
                         "self_footprint_score": m.get("self_footprint_score", 0.0),
                         "ema_risk_score": round(ema, 1), "good": good,
                         "good_streak": scan["good_streak"], "tags": sorted(tags),
                         "risk_delta_prev": scan["risk_delta_prev"],
                         "risk_slope": scan["risk_slope"],
                         "bet_share_jump": m.get("bet_share_jump", 0.0),
                         "late_money_ratio": m.get("late_money_ratio", 0.0),
                         "bet_pullback": m.get("bet_pullback", False),
                         "projected_room_share": m.get("projected_room_share", 0.0),
                         "bet_share": m.get("bet_share", 0.0),
                         "divergence": m.get("divergence", 0.0),
                         "recent_self_bets": m.get("recent_self_bets", 0),
                         "is_empty_or_dust": "EMPTY_OR_DUST_ROOM" in tags,
                         "is_self_solo_target": "SELF_SOLO_TARGET" in tags,
                         "is_self_whale_risk": "SELF_WHALE_RISK" in tags,
                         "is_whale": "WHALE" in tags,
                         "is_fomo": "FOMO" in tags,
                         "is_post_kill": "POST_KILL" in tags,
                         "is_late_snipe": "LATE_SNIPE" in tags,
                         "is_bait_switch": "BAIT_SWITCH" in tags,
                         "is_overdue_magnet": "OVERDUE_MAGNET" in tags,
                         "is_repeat_room": "REPEAT_ROOM" in tags})
        rows.sort(key=lambda m: (
            bool(set(m["tags"]).intersection({"EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET"})),
            m["effective_risk"],
            bool(set(m["tags"]).intersection({"WHALE", "FOMO", "POST_KILL", "BAIT_SWITCH", "LATE_SNIPE"})),
            "HEATING" in m["tags"],
            m["projected_room_share"], abs(m["divergence"]),
            abs(m["bet_share"] - .115), m["recent_self_bets"],
            (m["room_id"] - int(self.bot.issue_id or 0) % 8 - 1) % 8))
        best = rows[0] if rows else None
        if phase == "OPENING_OBSERVE_30S":
            action, decision = "OBSERVE_30S", "WAIT_OBSERVE"
        elif house["verdict"] == "SHADY_ANOMALY_SKIP":
            action, decision = "HARD_SKIP", "SKIP"
        elif house["verdict"] == "HOUSE_TRAP_SKIP" and (
            (best and best["effective_risk"] > 55)
            or all(set(row["tags"]).intersection(
                {"EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET", "LATE_MANIPULATION"}
            ) for row in rows)
        ):
            action, decision = "HARD_SKIP", "SKIP"
        elif best and best["good"] and best["good_streak"] >= 2:
            action, decision = "LOCK_GOOD_ROOM", "PLAY"
        else:
            action, decision = "SCAN_CONTINUE", "WAIT_SCAN"
        median_risk = rows[len(rows) // 2]["effective_risk"] if rows else 0.0
        safety_edge = median_risk - best["effective_risk"] if best else 0.0
        return {"scan_action": action, "verdict": action,
                "decision": decision, "room_ranking": rows,
                "scan_count": self.bot._skip_scan_count,
                "safety_edge_vs_median": round(safety_edge, 2),
                "tracking_best_room_id": best["room_id"] if best else None,
                "skip_house_note": house["house_thesis"]}


class ArbiterDecisionAI:
    def __init__(self, bot):
        self.bot = bot

    def decide(self, phase, elapsed, observe_s, house, gambler, skip, live_cd):
        breakdown = []
        best = skip.get("room_ranking", [None])[0]
        stage = gambler["self_gambler_state"]["slippage_stage"]
        def result(decision, gate, mult=0.0, room=None, readiness=0.0):
            return {"decision": decision, "gate": gate, "stake_multiplier": mult,
                    "override_room_id": room if decision == "PLAY" else None,
                    "entry_readiness_score": round(readiness, 1),
                    "decision_breakdown": list(breakdown)}
        if self.bot.auto_bet_paused or not self.bot.ws_connected:
            breakdown.append("Cổng 1: hệ thống tạm dừng hoặc WS chưa kết nối.")
            return result("SKIP", "SYSTEM_STOP")
        age = time.time() - self.bot.ws_last_stat_ts if self.bot.ws_last_stat_ts else 999
        if age > WS_STATS_STALE_AFTER_S or live_cd is None:
            breakdown.append("Cổng 1: dữ liệu WS cũ hoặc countdown chưa rõ.")
            return result("SKIP", "SYSTEM_STOP")
        if self.bot.current_balance is None or self.bot.current_balance <= 0 or live_cd <= LOCK_BUFFER_COUNTDOWN_S:
            breakdown.append("Cổng 1: số dư/countdown không an toàn.")
            return result("SKIP", "LOCKED_ANALYSIS_ONLY")
        if self.bot.stop_loss > 0 and self.bot.current_balance <= self.bot.stop_loss * 1.05:
            breakdown.append("Cổng 1: STOP_LOSS_NEAR.")
            return result("SKIP", "STOP_LOSS_NEAR")
        if self.bot.capital_preservation_threshold < 0 and (
            self.bot.total_profit <= self.bot.capital_preservation_threshold
        ):
            breakdown.append("Cổng 1: ngưỡng bảo toàn vốn đã chạm.")
            return result("SKIP", "CAPITAL_PRESERVATION")
        if self.bot.ws_total_players <= 0 or self.bot.ws_total_bet <= 0:
            breakdown.append("Cổng 1: ROOM_STATE_EMPTY.")
            return result("SKIP", "ROOM_STATE_EMPTY")
        if stage == "STAGE_4_EXHAUSTION_STOP":
            breakdown.append("Cổng 2: đã chạm giới hạn phiên.")
            return result("SESSION_STOP", "SESSION_STOP")
        if stage == "STAGE_3_DESPERATION":
            self.bot.auto_bet_paused = True
            breakdown.append("Cổng 2: STAGE 3, dừng auto-bet.")
            return result("SKIP", "HARD_SKIP")
        if stage == "STAGE_2_LOSS_CHASING" and self.bot.cooldown_rounds_remaining > 0:
            breakdown.append("Cổng 2: cooldown sau chuỗi thua.")
            return result("SKIP", "COOLING_DOWN")
        if self.bot.issue_joined_midround:
            breakdown.append("Cổng 3: JOINED_MIDROUND_OBSERVE_ONLY.")
            return result("SKIP", "JOINED_MIDROUND_OBSERVE_ONLY")
        if elapsed < observe_s:
            breakdown.append("Cổng 3: đang quan sát dòng tiền đầu ván.")
            return result("WAIT_OBSERVE", "WAIT_OBSERVE")
        if self.bot.ws_tick_count < 3 or self.bot.ws_total_players < MIN_SAMPLE_PLAYERS:
            breakdown.append("Cổng 3: EXTEND_OBSERVE_LOW_SAMPLE.")
            return result("WAIT_OBSERVE", "EXTEND_OBSERVE_LOW_SAMPLE")
        if house["verdict"] == "SHADY_ANOMALY_SKIP":
            breakdown.append("Cổng 4: bằng chứng Bayes yêu cầu bỏ ván.")
            return result("SKIP", "SKIP")
        if gambler["crowd_tilt_score"] >= 75 and house["house_round_threat_score"] >= 60:
            breakdown.append("Cổng 4: bẫy kép tâm lý đám đông và nhà cái.")
            return result("SKIP", "SKIP")
        if skip["scan_action"] == "HARD_SKIP":
            breakdown.append("Cổng 4: SkipAI phủ quyết.")
            return result("SKIP", "SKIP")
        best_risk = best["effective_risk"] if best else 95.0
        readiness = max(0.0, min(100.0, 100 - .40 * house["house_round_threat_score"]
                    - .25 * gambler["crowd_tilt_score"] - .20 * best_risk))
        if live_cd > self.bot.skip_cutoff:
            if not (skip["scan_action"] == "LOCK_GOOD_ROOM"
                    and house["verdict"] == "SAFE_TO_ENGAGE"
                    and gambler["verdict"] == "CALM_CROWD" and readiness >= 68 and best):
                breakdown.append("Cổng 4: tiếp tục quét đến cutoff.")
                return result("WAIT_SCAN", "WAIT_SCAN", readiness=readiness)
        else:
            forbidden = (readiness < 50 or
                         house["verdict"] in {"HOUSE_TRAP_SKIP", "SHADY_ANOMALY_SKIP"} or
                         best_risk > 45)
            if forbidden and not self.bot.allow_cutoff_fallback:
                breakdown.append("Cổng 4: cutoff mặc định SKIP để giữ vốn.")
                return result("SKIP", "SKIP", readiness=readiness)
        if not best or set(best["tags"]).intersection(
                {"EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET", "SELF_WHALE_RISK"}):
            breakdown.append("Cổng 4: phòng tốt nhất không hợp lệ.")
            return result("SKIP", "SKIP", readiness=readiness)
        mult = .50 if readiness >= 80 else .35 if readiness >= 65 else .20 if readiness >= 50 else 0
        if (
            stage == "STAGE_1_EUPHORIA_WIN"
            or house.get("retention_trap_signals")
            or house["house_bias_audit"]["edge_confidence"] <= .20
        ):
            mult = min(.25, mult * .5)
        mult = min(mult, self.bot.max_bet_multiplier, house["max_allowed_mult"], .50)
        if mult <= 0:
            breakdown.append("Cổng 4: hệ số cược bằng 0.")
            return result("SKIP", "SKIP", readiness=readiness)
        breakdown.append("Cổng 4: đạt tiêu chí phòng thủ.")
        return result("PLAY", "PLAY", mult, best["room_id"], readiness)


class GameBot(threading.Thread):
    def __init__(
        self,
        user_id,
        secret_key,
        bet_amount,
        asset_type="BUILD",
        ai_to_follow="arbiter",
        stop_loss: float = 0.0,
        capital_preservation_threshold: float = 0.0,
        allow_skip_extreme: bool = False,
        observe_seconds: float = 30.0,
        skip_cutoff: float = 13.5,
        max_rounds: int = 0,
        max_session_minutes: float = 0.0,
        take_profit: float = 0.0,
        allow_cutoff_fallback: bool = False,
        max_bet_multiplier: float = 0.50,
    ):
        super().__init__(daemon=True)

        self.USER_ID = int(user_id)
        self.SECRET_KEY = str(secret_key)
        self.base_bet = float(bet_amount) # Đổi tên từ bet_amount
        self.selected_currency_unit = asset_type
        self.ai_to_follow = str(ai_to_follow)
        
        # --- Cờ kiểm soát thread ---
        self.stop_flag = False
        
        # --- Toàn bộ "globals" từ bumx.py được chuyển thành "self" ---
        self.issue_id: Optional[int] = None
        self.issue_start_ts: Optional[float] = None
        self.count_down: Optional[float] = None
        self.killed_room: Optional[int] = None
        self.round_index: int = 0
        self.total_rounds_played: int = 0
        self.session_start_ts: float = time.time()
        self.issue_joined_midround: bool = False
        self.near_miss_count: int = 0
        self.opening_flow_summary: Dict[str, Any] = {}
        self._baseline_tick: Optional[int] = None
        self._tick_at_30s_elapsed: Optional[int] = None
        self._tick_at_18s_cd: Optional[int] = None
        self.session_start_ts: float = time.time()
        self.issue_joined_midround: bool = False
        self.near_miss_count: int = 0
        self.opening_flow_summary: Dict[str, Any] = {}
        self._baseline_tick: Optional[int] = None
        self._tick_at_30s_elapsed: Optional[int] = None
        self._tick_at_18s_cd: Optional[int] = None
        
        self.room_state: Dict[int, Dict[str, Any]] = {r: {"players": 0, "bet": 0, "player_influx": 0, "last_players": 0} for r in ROOM_ORDER}
        self.room_stats: Dict[int, Dict[str, Any]] = {r: {"kills": 0, "survives": 0, "last_kill_round": None, "last_players": 0, "last_bet": 0, "last_influx": 0} for r in ROOM_ORDER}

        self.predicted_room: Optional[int] = None 
        self.last_killed_room: Optional[int] = None
        self.prediction_locked: bool = False
        self.ai_skip_auto_mode: bool = bool(AI_SKIP_AUTO_MODE)
        self._last_logged_live_audit_sig: Optional[Tuple[Any, ...]] = None
        self._last_analyze_ts: float = 0.0
        self._last_analysis_tuple: Optional[Tuple[Any, ...]] = None
        self._last_wallet_error: Optional[str] = None

        self.current_balance: Optional[float] = None
        self.starting_balance: Optional[float] = None
        self.total_profit: float = 0.0
        self.last_balance_ts: Optional[float] = None
        self.last_balance_val: Optional[float] = None

        self.win_streak: int = 0
        self.lose_streak: int = 0
        self.max_win_streak: int = 0
        self.max_lose_streak: int = 0
        self.cooldown_rounds_remaining: int = 0
        self.peak_balance: Optional[float] = None
        self.max_session_drawdown_pct: Optional[float] = None
        self._round_tick_history: Dict[int, deque] = {}
        self._prelock_snapshots: Dict[int, Dict[str, Any]] = {}
        self._house_bias_tracker = HouseBiasTracker()
        self._last_whale_rooms = set()
        self._last_fomo_rooms = set()
        self._last_thin_rooms = set()
        self._last_late_snipe_rooms = set()

        self.use_autobet: bool = True # Bot này luôn tự cược
        self.stop_loss: float = max(0.0, float(stop_loss or 0.0))
        self.capital_preservation_threshold: float = float(capital_preservation_threshold or 0.0)
        self.auto_bet_paused: bool = False
        self.allow_skip_extreme: bool = bool(allow_skip_extreme)
        self.observe_seconds = max(30.0, min(45.0, float(observe_seconds)))
        self.skip_cutoff = max(10.8, min(18.0, float(skip_cutoff)))
        self.max_rounds = max(0, int(max_rounds))
        self.max_session_minutes = max(0.0, float(max_session_minutes))
        self.take_profit = max(0.0, float(take_profit))
        self.allow_cutoff_fallback = bool(allow_cutoff_fallback)
        self.max_bet_multiplier: float = min(1.0, max(0.0, float(max_bet_multiplier)))
        self.min_confidence_for_bet_increase: float = 0.7 

        self.bet_history: deque = deque(maxlen=500)
        self.bet_sent_for_issue: set = set()
        self.bet_pending_for_issue: set = set()
        self.ai_skip_auto_wins: int = 0
        self.ai_skip_auto_losses: int = 0

        self.last_msg_ts: float = time.time()
        self.BALANCE_POLL_INTERVAL: float = 4.0
        self._ws: Dict[str, Any] = {"ws": None} # Chứa instance WebSocket
        self._state_lock = threading.RLock()
        self._room_switch_lock = threading.Lock()
        self._room_switch_states: Dict[int, Dict[str, Any]] = {}
        self._ai_skip_scan_states: Dict[int, Dict[str, Any]] = {}
        self._skip_last_ws_tick_count: int = -1
        self._skip_scan_count: int = 0

        # --- Đồng bộ thời gian & trạng thái trực tiếp từ WebSocket ---
        self.ws_connected: bool = False
        self.ws_state: str = "connecting"
        self.ws_last_stat_ts: Optional[float] = None
        self.ws_countdown_ts: Optional[float] = None
        self.ws_initial_countdown: Optional[float] = None
        self.ws_last_heartbeat_ts: Optional[float] = None
        self.ws_server_time: Optional[float] = None
        self.ws_total_players: int = 0
        self.ws_total_bet: float = 0.0
        self.ws_tick_count: int = 0
        self.ws_rtt_ms: Optional[float] = None
        self._hb_sent_ts: Optional[float] = None
        self._last_ws_stats_resubscribe_ts: Optional[float] = None
        self._live_preview_report: Optional[Dict[str, Any]] = None
        self._last_room_metrics: Dict[str, Any] = {}
        self.ui_logs: deque = deque(maxlen=150)
        self.console_echo: bool = True

        self.killer_history: List[Dict[str, Any]] = []
        self.stats = {
            'house': {'games': 0, 'wins': 0, 'streak': 0, 'loss_streak': 0,
                      'saved_losses': 0, 'missed_wins': 0, 'avoid_accuracy': 0.0},
            'gambler': {'games': 0, 'wins': 0, 'streak': 0, 'loss_streak': 0,
                        'saved_losses': 0, 'missed_wins': 0, 'avoid_accuracy': 0.0},
            'skip': {'games': 0, 'wins': 0, 'losses': 0, 'plays': 0, 'skips': 0,
                     'saved_losses': 0, 'missed_wins': 0, 'win_rate': 0.0,
                     'streak': 0, 'loss_streak': 0},
            'arbiter': {'games': 0, 'wins': 0, 'losses': 0, 'plays': 0, 'skips': 0,
                        'saved_losses': 0, 'missed_wins': 0, 'win_rate': 0.0,
                        'streak': 0, 'loss_streak': 0}
        }
        self.scored_issue: set = set()
        self.pending_choices: Dict[str, Optional[str]] = {
            'house': None, 'gambler': None, 'skip': None, 'arbiter': None,
            'user_choice': None
        }
        self.is_fallback_mode: bool = False

        # --- 4 psychology modules ---
        self.psychology_ai = PsychologyBehaviorAI()
        self.crowd_intelligence = CrowdAndHouseIntelligenceEngine(self)
        self.house_ai = HousePsychologyAI(self)
        self.gambler_ai = GamblerPsychologyAI(self)
        self.skip_ai = SkipPsychologyAI(self)
        self.arbiter_ai = ArbiterDecisionAI(self)

    def notify(self, message: str, level: int = logging.INFO):
        logger.log(level, message)
        ts_msg = f"[{datetime.now(tz).strftime('%H:%M:%S')}] {message}"
        with self._state_lock:
            self.ui_logs.append(ts_msg)
        if self.console_echo:
            print(message, flush=True)

    def _enforce_stop_loss(self) -> bool:
        if (
            self.stop_loss <= 0
            or self.current_balance is None
            or self.current_balance > self.stop_loss
        ):
            return False
        self.notify(
            f"🤖[GameBot] ⚠️ ĐÃ CHẠM NGƯỠNG DỪNG LỖ ({self.stop_loss}). DỪNG TOOL.",
            logging.WARNING,
        )
        self.stop()
        return True
    
    # --- Các hàm (hàm global) từ bumx.py giờ là method của GameBot ---
    
    def log_debug(self, msg: str):
        try:
            logger.debug(msg)
        except Exception:
            pass

    def _parse_number(self, x: Any) -> Optional[float]:
        # (Giữ nguyên logic từ bumx.py)
        if x is None: return None
        if isinstance(x, (int, float)): return float(x)
        s = str(x)
        m = _num_re.search(s)
        if not m: return None
        token = m.group(0).replace(",", "")
        try:
            return float(token)
        except Exception:
            return None

    def human_ts(self) -> str:
        return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")

    def api_headers(self) -> Dict[str, str]:
        return {
            "content-type": "application/json",
            "user-agent": "Mozilla/5.0", 
            "user-id": str(self.USER_ID) if self.USER_ID else "",
            "user-secret-key": self.SECRET_KEY if self.SECRET_KEY else ""
        }

    def fetch_data(self, url, headers, silent=False):
        try:
            response = HTTP.get(url, headers=headers, timeout=15)
            if response.status_code == 200:
                j = response.json()
                if j.get('code') == 0:
                    return j.get('data')
            if not silent:
                logger.warning(f"Fetch_data error {url}: HTTP {response.status_code} {response.text}")
            return None
        except Exception as e:
            if not silent:
                logger.error(f"Fetch_data exception {url}: {e}")
            return None

    def _extract_amount_value(self, value: Any) -> Optional[float]:
        """Extract a numeric balance from scalar or nested dict fields without regex-scanning unrelated keys."""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float, str)):
            return self._parse_number(value)
        if isinstance(value, dict):
            lower_map = {str(k).lower(): v for k, v in value.items()}
            for key in ("balance", "available", "amount", "value", "total", "free"):
                if key in lower_map:
                    parsed = self._extract_amount_value(lower_map[key])
                    if parsed is not None:
                        return parsed
        return None

    def _parse_balance_from_json(self, j: Dict[str, Any]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        if not isinstance(j, dict):
            return None, None, None
        if j.get("code") not in (None, 0, 200) or j.get("success") is False or j.get("status") in ("error", "fail"):
            return None, None, None

        build, world, usdt = None, None, None
        raw_data = j.get("data") if isinstance(j.get("data"), (dict, list)) else j

        def scan_dict(mapping: Dict[str, Any], include_cwallet_generic: bool = False):
            nonlocal build, world, usdt
            lower_map = {str(k).lower(): v for k, v in mapping.items()}
            build_keys = ("ctoken_contribute", "ctoken", "build", "balance", "amount") if include_cwallet_generic else ("build", "ctoken", "ctoken_contribute")
            for key in build_keys:
                if build is None and key in lower_map:
                    build = self._extract_amount_value(lower_map[key])
            for key in ("ctoken_kusdt", "ctoken_usdt", "usdt", "kusdt", "usdt_balance", "usdt_amount"):
                if usdt is None and key in lower_map:
                    usdt = self._extract_amount_value(lower_map[key])
            for key in ("ctoken_xworld", "ctoken_world", "world", "xworld", "world_balance", "xworld_balance"):
                if world is None and key in lower_map:
                    world = self._extract_amount_value(lower_map[key])

        def scan_asset_list(items: List[Any]):
            nonlocal build, world, usdt
            for item in items:
                if not isinstance(item, dict):
                    continue
                lower_item = {str(k).lower(): v for k, v in item.items()}
                asset_name = None
                for key in ("asset_type", "asset", "currency", "symbol", "coin", "token", "name"):
                    if lower_item.get(key):
                        asset_name = str(lower_item[key]).strip().upper()
                        break
                if not asset_name:
                    continue
                val = self._extract_amount_value(item)
                if val is None:
                    continue
                if asset_name in ("BUILD", "CTOKEN", "CTOKEN_CONTRIBUTE") and build is None:
                    build = val
                elif asset_name in ("USDT", "KUSDT") and usdt is None:
                    usdt = val
                elif asset_name in ("XWORLD", "WORLD") and world is None:
                    world = val

        if isinstance(raw_data, list):
            scan_asset_list(raw_data)
        elif isinstance(raw_data, dict):
            cwallet = raw_data.get("cwallet")
            if isinstance(cwallet, dict):
                scan_dict(cwallet, include_cwallet_generic=True)
            scan_dict(raw_data, include_cwallet_generic=False)
            for container_key in ("wallet", "wallets", "user_asset", "assets", "balances", "list"):
                nested = raw_data.get(container_key)
                if isinstance(nested, dict):
                    scan_dict(nested, include_cwallet_generic=False)
                elif isinstance(nested, list):
                    scan_asset_list(nested)

        return build, world, usdt

    def balance_headers_for(
        self,
        uid: Optional[int] = None,
        secret: Optional[str] = None,
        origin: str = "https://xworld.info",
        referer: str = "https://xworld.info/",
    ) -> Dict[str, str]:
        h = {
            "accept": "*/*", "accept-language": "vi,en;q=0.9", "cache-control": "no-cache",
            "country-code": "vn", "origin": origin, "pragma": "no-cache",
            "referer": referer,
            "user-agent": "Mozilla/5.0 (Linux; Android 6.0; Nexus 5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36",
            "user-login": "login_v2", "xb-language": "vi-VN",
        }
        if uid is not None: h["user-id"] = str(uid)
        if secret: h["user-secret-key"] = str(secret)
        return h

    def _extract_selected_balance(self, j: Any, source_name: str, attempt: int, retries: int) -> Optional[float]:
        """Parse balance JSON from a wallet/user endpoint and record diagnostics when missing."""
        if isinstance(j, dict) and (j.get("code") not in (None, 0, 200) or j.get("success") is False or j.get("status") in ("error", "fail")):
            api_msg = j.get("msg") or j.get("message") or j.get("error") or ""
            self._last_wallet_error = f"{source_name}: API code={j.get('code')}, msg={api_msg}"
            logger.warning(
                "Wallet API returned error for %s from %s (attempt %d/%d): %s",
                self.selected_currency_unit,
                source_name,
                attempt,
                retries + 1,
                self._last_wallet_error,
            )
            return None

        build, world, usdt = self._parse_balance_from_json(j)
        new_val = None
        if self.selected_currency_unit == "BUILD":
            new_val = build
        elif self.selected_currency_unit == "USDT":
            new_val = usdt
        elif self.selected_currency_unit == "XWORLD":
            new_val = world

        if new_val is None:
            top_keys = list(j.keys()) if isinstance(j, dict) else type(j).__name__
            data_obj = j.get("data") if isinstance(j, dict) else None
            data_keys = list(data_obj.keys()) if isinstance(data_obj, dict) else type(data_obj).__name__
            cwallet_keys = (
                list(data_obj.get("cwallet", {}).keys())
                if isinstance(data_obj, dict) and isinstance(data_obj.get("cwallet"), dict)
                else None
            )
            self._last_wallet_error = (
                f"{source_name}: top_keys={top_keys}, data_keys={data_keys}, cwallet_keys={cwallet_keys}, "
                f"parsed={{BUILD:{build is not None}, USDT:{usdt is not None}, XWORLD:{world is not None}}}"
            )
            logger.warning(
                "Wallet response from %s did not contain a %s balance (attempt %d/%d): %s",
                source_name,
                self.selected_currency_unit,
                attempt,
                retries + 1,
                self._last_wallet_error,
            )
        return new_val

    def fetch_balances_3games(self, retries=2, timeout=6, params=None, uid=None, secret=None):
        uid = uid or self.USER_ID
        secret = secret or self.SECRET_KEY
        payload = {"user_id": int(uid) if uid is not None else None, "source": "home"}
        
        attempt = 0
        while attempt <= retries:
            attempt += 1
            new_val = None
            try:
                r = HTTP.post(
                    WALLET_API_URL,
                    json=payload,
                    headers=self.balance_headers_for(uid, secret),
                    timeout=timeout,
                )
                r.raise_for_status()
                new_val = self._extract_selected_balance(r.json(), "user_asset", attempt, retries)
            except Exception as e:
                self._last_wallet_error = f"user_asset: {e}"
                logger.warning(
                    "Wallet user_asset request attempt %d/%d failed: %s",
                    attempt,
                    retries + 1,
                    e,
                )

            if new_val is None:
                try:
                    r2 = HTTP.get(
                        USER_REGIST_URL,
                        headers=self.balance_headers_for(
                            uid,
                            secret,
                            origin="https://escapemaster.net",
                            referer="https://escapemaster.net/",
                        ),
                        timeout=timeout,
                    )
                    r2.raise_for_status()
                    new_val = self._extract_selected_balance(r2.json(), "user_regist", attempt, retries)
                except Exception as e:
                    self._last_wallet_error = f"user_regist: {e}"
                    logger.warning(
                        "Wallet user_regist fallback attempt %d/%d failed: %s",
                        attempt,
                        retries + 1,
                        e,
                    )

            if new_val is not None:
                with self._state_lock:
                    self._last_wallet_error = None
                    if self.last_balance_val is None:
                        self.starting_balance = new_val
                        self.last_balance_val = new_val
                        self.total_profit = 0.0
                    else:
                        self.last_balance_val = new_val
                        if self.starting_balance is not None:
                            self.total_profit = float(new_val) - float(self.starting_balance)
                    self.current_balance = new_val
                    if self.peak_balance is None or new_val > self.peak_balance:
                        self.peak_balance = new_val
                    if self.peak_balance:
                        drawdown = max(0.0, (self.peak_balance - new_val) / abs(self.peak_balance))
                        self.max_session_drawdown_pct = max(
                            float(self.max_session_drawdown_pct or 0.0),
                            drawdown,
                        )
                    self.last_balance_ts = time.time()
                    return self.current_balance

            if attempt <= retries:
                time.sleep(min(0.6 * attempt, 2))

        return self.current_balance

    def place_bet_http(self, issue: int, room_id: int, amount: float) -> dict:
        payload = {"asset_type": self.selected_currency_unit, "user_id": self.USER_ID, "room_id": int(room_id), "bet_amount": float(amount)}
        try:
            r = HTTP.post(BET_API_URL, headers=self.api_headers(), json=payload,
                          timeout=(1.5, 2.0))
            try:
                return r.json()
            except Exception:
                return {"raw": r.text, "http_status": r.status_code}
        except Exception as e:
            return {"error": str(e)}

    def enter_room_http(self, room_id: int) -> Dict[str, Any]:
        payload = {
            "asset_type": self.selected_currency_unit,
            "user_id": self.USER_ID,
            "room_id": int(room_id),
        }
        headers = self.api_headers()
        headers.update({
            "user-login": "login_v2",
            "origin": "https://escapemaster.net",
            "referer": "https://escapemaster.net/",
        })
        try:
            response = HTTP.post(
                ENTER_ROOM_API_URL, headers=headers, json=payload,
                timeout=(1.5, 2.0)
            )
            response.raise_for_status()
            result = response.json()
            if (
                isinstance(result, dict)
                and result.get("code") == 0
                and result.get("msg") == "ok"
            ):
                return result
            return {"error": f"Unexpected enter_room response: {result}"}
        except Exception as e:
            return {"error": str(e)}

    def request_room_switch(self, issue_id: int, recommendation: Dict[str, Any]):
        target_room_id = int(recommendation["to_room_id"])
        with self._room_switch_lock:
            if issue_id in self._room_switch_states:
                return
            self._room_switch_states[issue_id] = {
                "status": "pending",
                "room_id": target_room_id,
                "recommendation": dict(recommendation),
            }
            while len(self._room_switch_states) > 100:
                oldest_issue = next(iter(self._room_switch_states))
                if oldest_issue == issue_id:
                    break
                del self._room_switch_states[oldest_issue]

        threading.Thread(
            target=self._room_switch_worker,
            args=(issue_id, target_room_id, dict(recommendation)),
            daemon=True,
        ).start()

    def _room_switch_worker(
        self, issue_id: int, room_id: int, recommendation: Dict[str, Any]
    ):
        response = self.enter_room_http(room_id)
        succeeded = response.get("code") == 0 and response.get("msg") == "ok"
        with self._room_switch_lock:
            state = self._room_switch_states.get(issue_id)
            if state is not None:
                state["status"] = "switched" if succeeded else "failed"
                state["response"] = response

        if succeeded:
            self.notify(
                f"🤖[Psychology AI] Đã đổi sang {ROOM_NAMES[room_id]} "
                f"(risk {recommendation['to_risk_score']:.1f}/95, "
                f"thấp hơn phòng {ROOM_NAMES[recommendation['from_room_id']]})."
            )
        else:
            error = response.get("error") or response.get("msg") or response
            self.notify(
                f"🤖[Psychology AI] Đổi phòng thất bại; bỏ qua cược ván "
                f"{issue_id}. Lỗi: {error}",
                logging.ERROR,
            )

    def get_room_switch_state(self, issue_id: int) -> Dict[str, Any]:
        with self._room_switch_lock:
            state = self._room_switch_states.get(issue_id)
            return dict(state) if state is not None else {"status": "idle"}

    def _verify_switched_room_before_bet(
        self, switched_room_id: int, audit_report: Dict[str, Any]
    ) -> Tuple[bool, str]:
        """Final pre-bet safety check to prevent a switch becoming stale in-flight."""
        with self._state_lock:
            findings = audit_report.get("psychology_findings") or {}
            room_metrics = dict(self._last_room_metrics.get("per_room", {}))
            ws_age = findings.get("ws_data_age_s")
            _, live_cd, _, _ = self.get_synced_countdown()
            metric = room_metrics.get(switched_room_id, {})
            switch_state = self.get_room_switch_state(int(audit_report.get("issue_id") or 0))
            recommendation = switch_state.get("recommendation") or {}
            old_risk = float(recommendation.get("to_risk_score", metric.get("composite_risk_score", 0.0)) or 0.0)
            new_risk = float(metric.get("composite_risk_score",
                                        metric.get("risk_score",
                                                   findings.get("room_risk_scores", {}).get(str(switched_room_id), old_risk))) or 0.0)
            bet_share_jump = float(metric.get("bet_share_jump", 0.0) or 0.0)
            is_empty = (
                int(metric.get("players", 0) or 0) == 0
                or float(metric.get("bet", 0.0) or 0.0) <= 0
            )
            tags = set(metric.get("tags", []))
        if new_risk - old_risk > 15.0:
            return False, "PRE_BET_RISK_SPIKE_ABORT"
        if bet_share_jump >= 0.08:
            return False, "PRE_BET_RISK_SPIKE_ABORT"
        if is_empty or tags.intersection({"EMPTY_OR_DUST_ROOM", "SELF_SOLO_TARGET"}):
            return False, "PRE_BET_RISK_SPIKE_ABORT"
        if ws_age is None or ws_age > 3.5:
            return False, "PRE_BET_RISK_SPIKE_ABORT"
        if live_cd is None or live_cd <= 10.5:
            return False, "PRE_BET_RISK_SPIKE_ABORT"
        return True, ""

    def record_bet(self, issue: int, room_id: int, amount: float, resp: dict, algo_used: Optional[str] = None) -> dict:
        now = datetime.now(tz).strftime("%H:%M:%S")
        success = False
        if isinstance(resp, dict) and (resp.get("msg") == "ok" or resp.get("code") == 0 or resp.get("status") in ("ok", 1)):
            success = True
        
        rec = {
            "issue": issue, "room": room_id, "amount": float(amount), "time": now,
            "balance_before": float(self.current_balance) if self.current_balance is not None else None,
            "resp": resp, "result": "Đang", "algo": algo_used, "delta": 0.0, 
            "balance_diff_delta": None, "theoretical_pool_delta": None,
            "win_streak": self.win_streak, "lose_streak": self.lose_streak, "placed": success,
            "strategy": "skip" if "skip" in (algo_used or "").lower() else "arbiter",
        }
        self.bet_history.append(rec)
        if success:
            try:
                self.bet_sent_for_issue.add(issue)
            except Exception:
                pass
        return rec

    def place_bet_async(self, issue: int, room_id: int, amount: float, algo_used: Optional[str] = None, jitter: float = 0.25):
        try:
            self.bet_pending_for_issue.add(issue)
        except Exception:
            pass
        
        def worker():
            try:
                prediction_message = (
                    f"🤖[GameBot] Ván {issue}\n"
                    f"🔥 Đang cược: {amount:.4f} {self.selected_currency_unit} -> {ROOM_NAMES.get(room_id, room_id)}\n"
                    f"📈 Thuật toán: {algo_used}"
                )
                self.notify(prediction_message)

                time.sleep(random.uniform(0.02, jitter))
                res = self.place_bet_http(issue, room_id, amount)
                rec = self.record_bet(issue, room_id, amount, res, algo_used=algo_used)
                
                if isinstance(res, dict) and (res.get("msg") == "ok" or res.get("code") == 0 or res.get("status") in ("ok", 1)):
                    logger.info(f"✅ Đặt thành công {amount} {self.selected_currency_unit} vào {ROOM_NAMES.get(room_id, room_id)} (v{issue}).")
                else:
                    logger.error(f"❌ Đặt lỗi v{issue}: {res}")
                    self.notify(f"🤖[GameBot] ❌ Đặt cược ván {issue} THẤT BẠI. Lỗi: {res}", logging.ERROR)
            
            except Exception as e:
                logger.error(f"Lỗi khi đặt cược: {e}")
                self.notify(f"🤖[GameBot] ❌ Lỗi nghiêm trọng khi đặt cược: {e}", logging.ERROR)
            finally:
                try:
                    self.bet_pending_for_issue.discard(issue)
                except Exception:
                    pass
        threading.Thread(target=worker, daemon=True).start()

    def analyze_data(self, headers, asset_mode):
        TREND_MULTIPLIER = 15
        OVERDUE_THRESHOLD = 20
        OVERDUE_PENALTY = 4.0

        url_10 = f"https://api.escapemaster.net/escape_game/recent_10_issues?asset={asset_mode}"
        url_100_stats = f"https://api.escapemaster.net/escape_game/recent_100_issues?asset={asset_mode}"
        url_100_list = f"https://api.escapemaster.net/escape_game/recent_issues?asset={asset_mode}&page=1&limit=100"
        
        data_10 = self.fetch_data(url_10, headers, silent=True)
        data_100_stats = self.fetch_data(url_100_stats, headers, silent=True)
        data_100_list = self.fetch_data(url_100_list, headers, silent=self.is_fallback_mode)
        
        if not all([data_10, data_100_stats]):
            if not self.is_fallback_mode:
                logger.warning("Failed to fetch critical AI data (10 or 100 stats).")
            self.is_fallback_mode = True
            return None, [], "N/A", {}, "N/A", "N/A", "N/A", "N/A", 0, {}
        
        prev_fallback = self.is_fallback_mode
        self.is_fallback_mode = data_100_list is None
        if self.is_fallback_mode and not prev_fallback:
            logger.warning("Falling back, 100 issue list not available.")

        if not self.killer_history:
            seed_source = list(reversed(data_100_list)) if (not self.is_fallback_mode and data_100_list) else list(reversed(data_10))
            for item in seed_source[-100:]:
                try:
                    iss_id = item.get('issue_id')
                    kr_id = int(item.get('killed_room_id'))
                    kr_name = ROOM_NAMES.get(kr_id)
                    if iss_id and kr_name and iss_id not in [h['issue'] for h in self.killer_history]:
                        self.killer_history.append({'issue': iss_id, 'room': kr_name})
                except Exception:
                    pass

        current_issue = data_10[0]
        current_issue_id = current_issue.get('issue_id')
        try:
            killed_room_id = int(current_issue.get('killed_room_id'))
        except Exception:
            killed_room_id = 0
        current_killed_room_name = ROOM_NAMES.get(killed_room_id, "N/A")

        if (
            self.last_killed_room is None
            and killed_room_id in ROOM_ORDER
            and (self.issue_id is None or str(current_issue_id) != str(self.issue_id))
        ):
            self.last_killed_room = killed_room_id
        
        if current_issue_id and current_issue_id not in [h['issue'] for h in self.killer_history]:
            self.killer_history.append({'issue': current_issue_id, 'room': current_killed_room_name})
            if len(self.killer_history) > 100:
                self.killer_history.pop(0)

        killed_counts_10 = {r: 0 for r in ROOM_ORDER}
        for item in data_10:
            try:
                kr_id = int(item.get('killed_room_id'))
                if kr_id in killed_counts_10:
                    killed_counts_10[kr_id] += 1
            except Exception:
                pass
        rates_10 = {ROOM_NAMES.get(k): 100 - (v * 10) for k, v in killed_counts_10.items()}
        
        stats_100 = data_100_stats.get('room_id_2_killed_times', {})
        rates_100 = {ROOM_NAMES.get(rid): 100 - stats_100.get(str(rid), 0) for rid in ROOM_ORDER}
        
        trends = {}
        rounds_since_kill = {name: 100 for name in ROOM_NAMES.values()}
        if not self.is_fallback_mode:
            for i, issue in enumerate(data_100_list):
                try:
                    room_id = int(issue.get('killed_room_id'))
                    room_name = ROOM_NAMES.get(room_id)
                    if room_name and rounds_since_kill[room_name] == 100:
                        rounds_since_kill[room_name] = i
                except Exception:
                    pass
                    
        for rid, room_name in ROOM_NAMES.items():
            freq_10 = killed_counts_10.get(rid, 0) / 10.0
            freq_100 = stats_100.get(str(rid), 0) / 100.0
            trend_diff = freq_10 - freq_100
            is_overdue = (rounds_since_kill.get(room_name, 0) > OVERDUE_THRESHOLD) if not self.is_fallback_mode else False
            trends[room_name] = (trend_diff, is_overdue, rounds_since_kill.get(room_name, 0) if not self.is_fallback_mode else 0)
        
        # API history is retained as an empirical baseline only; it never selects a safe room.
        final_rates = {}
        for name in ROOM_NAMES.values():
            base_rate = (rates_10.get(name, 100) * 0.4 + rates_100.get(name, 100) * 0.6)
            trend_diff, _, since_kill = trends.get(name, (0, False, 0))
            if trend_diff > 0.05:
                base_rate -= (trend_diff * TREND_MULTIPLIER)
            final_rates[name] = base_rate
        
        patterns = PatternDetector().detect_patterns(self.killer_history)
        sorted_rates = sorted(final_rates.items(), key=lambda x: x[1], reverse=True)
        
        try:
            conn = sqlite3.connect(DATABASE_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM game_history WHERE issue_id = ?", (current_issue_id,))
            if cursor.fetchone() is None:
                cursor.execute('''
                    INSERT INTO game_history (issue_id, killed_room_id, room_rates, trends, timestamp, asset_type)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (
                    current_issue_id,
                    killed_room_id,
                    json.dumps({
                        "rates_10": rates_10,
                        "rates_100": rates_100,
                        "final_rates": final_rates,
                    }),
                    json.dumps(trends),
                    datetime.now(tz).isoformat(),
                    asset_mode,
                ))
                conn.commit()
            conn.close()
        except Exception as e:
            logger.error(f"Database save error: {e}")

        return (current_issue_id, sorted_rates, current_killed_room_name, trends,
                "N/A", "N/A", "N/A", "N/A", 0.0, patterns)

    def analysis_loop(self):
        while not self.stop_flag:
            started_at = time.monotonic()
            try:
                self._last_analysis_tuple = self.analyze_data(
                    self.api_headers(), self.selected_currency_unit
                )
                self._last_analyze_ts = time.time()
            except Exception as e:
                logger.error(f"Live AI analysis failed: {e}", exc_info=True)
            time.sleep(max(0.0, 1.0 - (time.monotonic() - started_at)))

    def audit_round(self, choices, sorted_rates, patterns, elapsed, trends=None, adv_confidence=0.0):
        # Vô hiệu hóa hoàn toàn cơ chế tự nhân cược max_bet_multiplier = 2.0
        self.max_bet_multiplier = min(float(getattr(self, "max_bet_multiplier", 1.0) or 1.0), 1.0)

        choices_by_ai = {
            "ai1": choices.get("ai1", "N/A"),
            "ai2": choices.get("ai2", "N/A"),
            "ai3": choices.get("ai3", "N/A"),
            "adv": choices.get("adv", "N/A"),
        }
        state = {rid: self.room_state.get(rid, {}) for rid in ROOM_ORDER}
        total_players = sum(max(0, int(room.get("players", 0) or 0)) for room in state.values())
        total_bet = sum(max(0.0, float(room.get("bet", 0) or 0)) for room in state.values())
        player_shares, bet_shares, avg_bets, divergences = {}, {}, {}, {}
        for rid, room in state.items():
            players = max(0, int(room.get("players", 0) or 0))
            bet = max(0.0, float(room.get("bet", 0) or 0))
            player_shares[rid] = players / total_players if total_players else 0.0
            bet_shares[rid] = bet / total_bet if total_bet else 0.0
            avg_bets[rid] = bet / players if players else 0.0
            divergences[rid] = bet_shares[rid] - player_shares[rid]

        avg_values = list(avg_bets.values())
        avg_mean = sum(avg_values) / len(avg_values) if avg_values else 0.0
        populated_avg = [v for v in avg_values if v > 0]
        median_avg = float(np.median(populated_avg)) if populated_avg else 0.0
        mad = (
            float(np.median([abs(v - median_avg) for v in populated_avg]))
            if populated_avg else 0.0
        )
        whale_zscores = {}
        for rid in ROOM_ORDER:
            if mad > 0:
                whale_zscores[rid] = 0.6745 * (avg_bets[rid] - median_avg) / mad
            elif median_avg > 0:
                whale_zscores[rid] = (avg_bets[rid] - median_avg) / median_avg
            else:
                whale_zscores[rid] = 0.0
        whale_rooms = [
            rid for rid in ROOM_ORDER
            if divergences[rid] >= 0.08 and whale_zscores[rid] >= 1.8
        ]
        fomo_rooms = [
            rid for rid in ROOM_ORDER
            if state[rid].get("players", 0) >= 2
            and state[rid].get("bet", 0) > 0
            and divergences[rid] <= -0.05
        ]
        hhi_bet = sum(share ** 2 for share in bet_shares.values())
        entropy_bet = (
            -sum(share * math.log(share) for share in bet_shares.values() if share > 0) / math.log(8)
            if total_bet > 0 else 0.0
        )

        try:
            _, count_down, _, _ = self.get_synced_countdown()
        except (TypeError, ValueError):
            count_down = None
        ws_data_age_s = (
            max(0.0, time.time() - self.ws_last_stat_ts)
            if self.ws_last_stat_ts is not None else None
        )
        total_abs_influx = sum(abs(int(room.get("player_influx", 0) or 0)) for room in state.values())
        influx_ratio = total_abs_influx / total_players if total_players else 0.0
        total_abs_player_change = 0
        total_abs_bet_change = 0.0
        influx_reversals = 0
        room_player_deltas = {}
        room_bet_deltas = {}
        for rid, room in state.items():
            previous_players = int(self.room_stats[rid].get("last_players", 0) or 0)
            previous_bet = float(self.room_stats[rid].get("last_bet", 0) or 0)
            previous_influx = int(self.room_stats[rid].get("last_influx", 0) or 0)
            current_players = int(room.get("players", 0) or 0)
            current_bet = float(room.get("bet", 0) or 0)
            current_influx = int(room.get("player_influx", 0) or 0)
            room_player_deltas[rid] = current_players - previous_players
            room_bet_deltas[rid] = current_bet - previous_bet
            total_abs_player_change += abs(current_players - previous_players)
            total_abs_bet_change += abs(current_bet - previous_bet)
            if current_influx and previous_influx and current_influx * previous_influx < 0:
                influx_reversals += 1
        player_change_ratio = total_abs_player_change / total_players if total_players else 0.0
        bet_change_ratio = total_abs_bet_change / total_bet if total_bet else 0.0
        late_tick_instability = (
            "HIGH" if count_down is not None and count_down <= 16
            and (max(influx_ratio, player_change_ratio, bet_change_ratio) >= 0.15 or influx_reversals >= 3)
            else "MEDIUM" if count_down is not None and count_down <= 16
            and (max(influx_ratio, player_change_ratio, bet_change_ratio) >= 0.08 or influx_reversals >= 2)
            else "LOW"
        )

        pattern_data = patterns or {}
        cycles = pattern_data.get("cycles", {}) or {}
        cycle_score = float(cycles.get("score", 0) or 0)
        clustering = float(pattern_data.get("clustering", 0) or 0)
        low_volatility = float(pattern_data.get("low_volatility", 0) or 0)
        history_games = len(self.killer_history)
        flat_crowd = (
            total_bet > 0 and entropy_bet >= 0.96
            and hhi_bet <= 0.14 and max(bet_shares.values(), default=0.0) <= 0.20
        )

        trend_map = trends or {}
        if self.last_killed_room in ROOM_ORDER:
            last_killed_share = player_shares.get(self.last_killed_room, 0.0)
            last_killed_bet_share = bet_shares.get(self.last_killed_room, 0.0)
            if last_killed_share >= 0.25 or last_killed_bet_share >= 0.25:
                post_kill_reaction = "Đám đông quay lại phòng vừa bị diệt, dấu hiệu bắt cầu gan."
            elif (last_killed_share <= 0.04 or last_killed_bet_share <= 0.04) and total_players:
                post_kill_reaction = "Người chơi né mạnh phòng vừa bị diệt, dòng người dồn sang phòng khác."
            else:
                post_kill_reaction = "Chưa thấy né tránh hoặc đổ dồn cực đoan vào phòng vừa bị diệt."
        else:
            post_kill_reaction = "Chưa có dữ liệu phòng vừa bị diệt trong phiên."

        branch_quality = {}
        for ai, result in choices_by_ai.items():
            stats = self.stats[ai]
            games = int(stats.get("games", 0))
            wins = int(stats.get("wins", 0))
            loss_streak = int(stats.get("loss_streak", 0))
            win_rate = wins / games if games else 0.0
            min_games = 20 if ai == "adv" else 10
            min_rate = 0.875 if ai == "adv" else 0.80
            # Nhánh trả N/A hoặc thua liên tiếp (>=2) bị hạ trọng số về 0
            trusted = (
                result != "N/A" and games >= min_games and win_rate > min_rate
                and loss_streak < 2
            )
            rank_weight = 0.0 if not trusted else (win_rate * (0.5 if loss_streak == 1 else 1.0))
            branch_quality[ai] = {
                "games": games, "wins": wins, "win_rate": win_rate,
                "loss_streak": loss_streak, "trusted": trusted,
                "rank_weight": rank_weight, "streak": int(stats.get("streak", 0)),
            }
        trusted_branches = [ai for ai, item in branch_quality.items() if item["trusted"]]
        best_live_ai = max(
            trusted_branches,
            key=lambda ai: (branch_quality[ai]["rank_weight"], branch_quality[ai]["games"]),
            default="NONE",
        )
        adv_trusted = branch_quality["adv"]["trusted"]
        valid_choices = [choices_by_ai[ai] for ai in choices_by_ai if choices_by_ai[ai] != "N/A"]
        distinct_choices = set(valid_choices)
        na_count = sum(choice == "N/A" for choice in choices_by_ai.values())
        if len(valid_choices) == 4 and len(distinct_choices) == 1:
            ai_consensus = "STRONG"
        elif len(distinct_choices) >= 3 or na_count >= 2:
            ai_consensus = "CONFLICT"
        else:
            ai_consensus = "PARTIAL"
        candidate_counts = Counter(
            choices_by_ai[ai] for ai in trusted_branches
            if choices_by_ai[ai] != "N/A"
        )
        consensus_room_name, consensus_count = candidate_counts.most_common(1)[0] if candidate_counts else (None, 0)
        consensus_room_id = room_names_to_id.get(consensus_room_name) if consensus_room_name else None
        target_bet_share = bet_shares.get(consensus_room_id, 0.0) if consensus_room_id else 0.0
        target_is_high_bet_trap = (
            consensus_room_id is not None and (consensus_room_id in whale_rooms or target_bet_share >= 0.30)
        )
        safe_consensus = consensus_count >= 2 and consensus_room_id is not None and not target_is_high_bet_trap
        follow_ai = max(
            (
                ai for ai in trusted_branches
                if choices_by_ai[ai] == consensus_room_name
            ),
            key=lambda ai: (branch_quality[ai]["rank_weight"], branch_quality[ai]["games"]),
            default="NONE",
        )

        high_risk_rooms = []
        room_risks = {}
        max_bet_share = max(bet_shares.values(), default=0.0)
        max_whale_zscore = max(whale_zscores.values(), default=0.0)
        crowd_imbalance = max(
            (
                max(0.0, player_shares[rid] - bet_shares[rid])
                for rid in ROOM_ORDER
                if state[rid].get("players", 0) >= 2 and state[rid].get("bet", 0) > 0
            ),
            default=0.0,
        )
        post_kill_chasing = bool(
            self.last_killed_room in ROOM_ORDER
            and (
                player_shares.get(self.last_killed_room, 0.0) >= 0.25
                or bet_shares.get(self.last_killed_room, 0.0) >= 0.25
            )
        )
        for rid in ROOM_ORDER:
            players = int(state[rid].get("players", 0) or 0)
            bet = float(state[rid].get("bet", 0.0) or 0.0)
            is_empty = players == 0 or bet <= 0 or (
                bet_shares[rid] < 0.02 and total_players >= 12
            )
            risk = 25.0 if is_empty else 8.0
            if is_empty:
                risk += 20.0 if players == 0 else 12.0
            risk += min(25.0, max(0.0, bet_shares[rid] - 0.125) * 70.0)
            if whale_zscores[rid] >= 1.5:
                risk += min(20.0, 6.0 + (whale_zscores[rid] - 1.5) * 8.0)
            if (
                state[rid].get("players", 0) >= 2
                and state[rid].get("bet", 0) > 0
                and divergences[rid] <= -0.05
            ):
                risk += min(15.0, abs(divergences[rid]) * 100.0)
            if count_down is not None and count_down <= 16:
                room_flow = (
                    abs(room_player_deltas[rid]) / max(total_players, 1)
                    + abs(room_bet_deltas[rid]) / max(total_bet, 1.0)
                )
                risk += min(20.0, room_flow * 100.0)
            if post_kill_chasing and rid == self.last_killed_room:
                risk += 10.0
            room_risks[rid] = min(95.0, round(risk, 1))
        for rid in sorted(ROOM_ORDER, key=lambda room_id: room_risks[room_id], reverse=True):
            if room_risks[rid] >= 25.0:
                reasons = []
                if whale_zscores[rid] >= 1.8:
                    reasons.append("cá voi gom cược bình quân lệch cao")
                if divergences[rid] <= -0.05:
                    reasons.append("đám đông nhỏ lẻ FOMO tập trung")
                if bet_shares[rid] >= 0.25:
                    reasons.append("tỷ trọng tiền cược co cụm cao")
                if count_down is not None and count_down <= 16 and (
                    room_player_deltas[rid] != 0 or abs(room_bet_deltas[rid]) > 0.01
                ):
                    reasons.append("dòng người/tiền đổi nhanh sát giờ khóa")
                if post_kill_chasing and rid == self.last_killed_room:
                    reasons.append("đám đông quay lại phòng vừa bị diệt")
                high_risk_rooms.append({
                    "room_id": rid,
                    "risk_score": room_risks[rid],
                    "reason": ", ".join(reasons[:2]) or "rủi ro cấu trúc cao",
                })

        selected_ai = {"1": "ai1", "2": "ai2", "3": "ai3", "5": "adv"}.get(self.ai_to_follow)
        selected_stats = branch_quality.get(selected_ai, {}) if selected_ai else {}
        critical_flags = []
        if self.is_fallback_mode:
            critical_flags.append("FALLBACK_MODE")
        if self.auto_bet_paused:
            critical_flags.append("AUTOBET_PAUSED")
        if not self.ws_connected or ws_data_age_s is None or ws_data_age_s > WS_STATS_STALE_AFTER_S:
            critical_flags.append("WS_DATA_STALE")
        if count_down is None:
            critical_flags.append("COUNTDOWN_UNKNOWN")
        if self.stop_loss > 0 or self.starting_balance is not None:
            if self.current_balance is None:
                critical_flags.append("BALANCE_UNKNOWN")
            elif self.stop_loss > 0 and self.current_balance <= self.stop_loss * 1.05:
                critical_flags.append("STOP_LOSS_NEAR")
        if self.capital_preservation_threshold < 0 and self.total_profit <= self.capital_preservation_threshold:
            critical_flags.append("CAPITAL_PRESERVATION")
        if selected_stats and selected_stats.get("games", 0) >= 15 and selected_stats.get("win_rate", 0) < 0.80:
            critical_flags.append("FOLLOWED_AI_LOW_WIN_RATE")
        if total_players == 0 or total_bet == 0:
            critical_flags.append("ROOM_STATE_EMPTY")

        ordinary_flags = []
        if len(distinct_choices) >= 3 or na_count >= 2:
            ordinary_flags.append("AI_CONFLICT")
        psychology_flags = []
        if max_whale_zscore >= 1.8 or hhi_bet >= 0.25 or max_bet_share >= 0.35:
            psychology_flags.append("WS_CROWD_OR_BET_CONCENTRATION")
        if fomo_rooms:
            psychology_flags.append("WS_FOMO_HERDING")
        if count_down is not None and count_down <= 16 and (
            max(influx_ratio, player_change_ratio, bet_change_ratio) >= 0.08
            or influx_reversals >= 2
        ):
            psychology_flags.append("WS_LATE_FLOW_SHOCK")
        if post_kill_chasing:
            psychology_flags.append("WS_POST_KILL_CHASING")
        if consensus_room_id is not None and (consensus_room_id in fomo_rooms or target_bet_share >= 0.25):
            ordinary_flags.append("TARGET_CROWD_OR_BET_CONCENTRATION")

        red_flags = critical_flags + ordinary_flags + psychology_flags
        skip = bool(critical_flags) or len(psychology_flags) >= 2
        if not trusted_branches:
            skip = True
            red_flags.append("NO_TRUSTED_AI")
        if not safe_consensus or consensus_room_id in whale_rooms:
            skip = True
            red_flags.append("NO_SAFE_AI_CONSENSUS")
        late_flow_pressure = max(influx_ratio, player_change_ratio, bet_change_ratio)
        risk = 10.0
        risk += min(25.0, max(0.0, hhi_bet - 0.125) * 80.0)
        risk += min(20.0, max(0.0, max_bet_share - 0.20) * 40.0)
        risk += min(20.0, max(0.0, max_whale_zscore - 1.5) * 6.0)
        risk += min(15.0, crowd_imbalance * 100.0)
        if count_down is not None and count_down <= 16:
            risk += min(15.0, late_flow_pressure * 80.0)
        if post_kill_chasing:
            risk += 10.0
        risk = min(95.0, risk)
        if risk >= 60.0:
            skip = True
            red_flags.append("HIGH_WS_BEHAVIORAL_RISK")
        risk_level = "LOW" if risk < 25 else "MEDIUM" if risk < 50 else "HIGH" if risk < 70 else "EXTREME"
        decision = "SKIP" if skip else "PLAY"
        if decision == "SKIP" or risk >= 60.0:
            stake_multiplier = 0.0
        elif risk_level == "MEDIUM":
            stake_multiplier = 0.5 if risk < 40.0 else 0.25
        else:
            clean_consensus = (
                ai_consensus == "STRONG" and late_tick_instability == "LOW"
                and not whale_rooms and not fomo_rooms
            )
            stake_multiplier = 1.0 if clean_consensus else 0.75
        stake_multiplier = round(min(stake_multiplier, self.max_bet_multiplier, 1.0), 4)

        if not skip:
            recommended_ai = {"ai1": "1", "ai2": "2", "ai3": "3", "adv": "5"}[follow_ai]
        else:
            recommended_ai = "SKIP"
        if late_tick_instability == "HIGH":
            crowd_state = "POST_LOSS_PANIC"
        elif whale_rooms or hhi_bet >= 0.25:
            crowd_state = "WHALE_CONCENTRATED"
        elif fomo_rooms:
            crowd_state = "FOMO_HERDING"
        elif flat_crowd:
            crowd_state = "FLAT_NOISE"
        else:
            crowd_state = "BALANCED"
        if not total_players or not total_bet:
            red_flags.append("LIVE_ROOM_DATA_MISSING")

        audit_note = (
            "Adv chưa đạt >=20 ván, win-rate >87.5% và loss-streak <2; feature train dùng prefix lịch sử, bỏ live-state."
            if not adv_trusted else
            "Adv đạt ngưỡng; feature train dùng prefix lịch sử, không dùng room-state hiện tại hoặc overdue."
        )
        thesis = (
            f"{'SKIP' if skip else 'PLAY'}: rủi ro tâm lý WS {risk:.1f}% ({risk_level}); "
            f"tập trung cược HHI {hhi_bet:.3f}, dòng tiền/đám đông lệch {crowd_imbalance * 100:.1f}%, "
            f"biến động tick {late_flow_pressure * 100:.1f}%. "
            f"AI chỉ chọn phòng; dữ liệu WS {ws_data_age_s:.1f}s tuổi."
            if ws_data_age_s is not None else
            f"{'SKIP' if skip else 'PLAY'}: chưa có tick thống kê WS mới để xác nhận tâm lý đám đông."
        )
        room_switch_blockers = [
            flag for flag in critical_flags
            if flag in {
                "AUTOBET_PAUSED",
                "WS_DATA_STALE",
                "COUNTDOWN_UNKNOWN",
                "STOP_LOSS_NEAR",
                "BALANCE_UNKNOWN",
                "CAPITAL_PRESERVATION",
                "ROOM_STATE_EMPTY",
            }
        ]
        room_switch_data_valid = not (
            self.auto_bet_paused
            or not self.ws_connected
            or ws_data_age_s is None
            or ws_data_age_s > WS_STATS_STALE_AFTER_S
            or count_down is None
            or count_down <= 10
            or total_players <= 0
            or total_bet <= 0
            or (self.stop_loss > 0 and (
                self.current_balance is None
                or self.current_balance <= self.stop_loss * 1.05
            ))
            or (
                self.capital_preservation_threshold < 0
                and self.total_profit <= self.capital_preservation_threshold
            )
        )
        report = {
            "issue_id": int(self.issue_id or 0),
            "market_regime": (
                "THIN_LIQUIDITY" if (total_players < 10 or total_bet <= 0)
                else "WHALE_DOMINATED" if (hhi_bet >= 0.24 or max_bet_share >= 0.32 or max_whale_zscore >= 2.2)
                else "LATE_MANIPULATION" if (count_down is not None and count_down <= FINAL_LATE_SHOCK_WINDOW_S
                                             and (late_flow_pressure >= 0.14 or influx_reversals >= 3))
                else "RETAIL_FOMO" if len(fomo_rooms) >= 2
                else "POST_KILL_SHOCK" if post_kill_chasing
                else "UNIFORM_NOISE"
            ),
            "house_bias_audit": self._house_bias_tracker.audit(),
            "crowd_state": crowd_state,
            "psychology_findings": {
                "whale_room_ids": whale_rooms,
                "fomo_room_ids": fomo_rooms,
                "post_kill_reaction": post_kill_reaction,
                "late_tick_instability": late_tick_instability,
                "ws_behavior_flags": psychology_flags,
                "bet_hhi": round(hhi_bet, 4),
                "largest_bet_share": round(max_bet_share, 4),
                "largest_whale_zscore": round(max_whale_zscore, 3),
                "crowd_imbalance": round(crowd_imbalance, 4),
                "late_flow_pressure": round(late_flow_pressure, 4),
                "ws_data_age_s": round(ws_data_age_s, 2) if ws_data_age_s is not None else None,
                "room_risk_scores": {
                    str(rid): room_risks[rid] for rid in ROOM_ORDER
                },
            },
            "model_trust_audit": {
                "adv_trusted": adv_trusted,
                "best_live_ai": best_live_ai,
                "ai_consensus": ai_consensus,
                "audit_note": audit_note,
            },
            "high_risk_rooms": high_risk_rooms,
            "red_flags": list(dict.fromkeys(red_flags)),
            "behavioral_thesis": thesis,
            "behavioral_risk_score": round(risk, 1),
            "risk_level": risk_level,
            "decision": decision,
            "ai_candidate_room_id": consensus_room_id if consensus_count >= 2 else None,
            "room_switch_eligible": room_switch_data_valid,
            "room_switch_data_valid": room_switch_data_valid,
            "room_switch_blockers": room_switch_blockers,
            "recommended_ai_to_follow": recommended_ai,
            "override_room_id": consensus_room_id if decision == "PLAY" else None,
            "stake_multiplier": stake_multiplier,
        }
        rate_map = {
            room_names_to_id[name]: float(val)
            for name, val in (sorted_rates or [])
            if name in room_names_to_id
        }
        trend_by_id = {
            room_names_to_id[name]: val
            for name, val in trend_map.items()
            if name in room_names_to_id
        }
        per_room_metrics = {
            rid: {
                "player_share": player_shares[rid],
                "bet_share": bet_shares[rid],
                "avg_bet": avg_bets[rid],
                "divergence": divergences[rid],
                "whale_zscore": whale_zscores[rid],
                "risk_score": room_risks[rid],
                "players": int(state[rid].get("players", 0) or 0),
                "bet": float(state[rid].get("bet", 0.0) or 0.0),
                "player_influx": int(state[rid].get("player_influx", 0) or 0),
                "player_delta": room_player_deltas[rid],
                "bet_delta": room_bet_deltas[rid],
                "final_rate": rate_map.get(rid),
                "is_whale": rid in whale_rooms,
                "is_fomo": rid in fomo_rooms,
                "is_post_kill": post_kill_chasing and rid == self.last_killed_room,
            }
            for rid in ROOM_ORDER
        }
        with self._state_lock:
            self._last_room_metrics = {
                "per_room": per_room_metrics,
                "hhi_bet": hhi_bet,
                "entropy_bet": entropy_bet,
                "clustering": clustering,
                "cycle_score": cycle_score,
                "cycle_length": int(cycles.get("length", 0) or 0),
                "alternating": float(pattern_data.get("alternating", 0) or 0),
                "low_volatility": low_volatility,
                "influx_ratio": influx_ratio,
                "history_games": history_games,
                "branch_quality": branch_quality,
                "choices_by_ai": choices_by_ai,
                "rate_map": rate_map,
                "trends": trend_by_id,
                "consensus_room_id": consensus_room_id,
            }
        return report

    def _update_ai_skip_scan(
        self,
        report: Dict[str, Any],
        ws_tick_count: int,
        count_down: Optional[float],
    ) -> Optional[Dict[str, Any]]:
        """Update a per-issue, per-WS-tick room ranking and decide whether to wait or commit."""
        issue_id = int(report.get("issue_id") or 0)
        if not issue_id:
            return None

        scan = self._ai_skip_scan_states.get(issue_id)
        if scan is None:
            scan = {
                "scan_count": 0,
                "prev_ws_tick_count": None,
                "baseline_risk_by_room": {},
                "prev_snapshot": {},
                "ema_risk_by_room": {},
                "good_streak_by_room": {rid: 0 for rid in ROOM_ORDER},
                "room_ranking": [],
                "good_room_ids": [],
                "tracking_best_room_id": None,
                "all_rooms_unfavorable": True,
            }
            self._ai_skip_scan_states[issue_id] = scan
            while len(self._ai_skip_scan_states) > 100:
                oldest_issue = next(iter(self._ai_skip_scan_states))
                if oldest_issue == issue_id:
                    break
                del self._ai_skip_scan_states[oldest_issue]

        previous_ws_tick_count = scan["prev_ws_tick_count"]
        if scan["prev_ws_tick_count"] != ws_tick_count:
            scan_count = scan["scan_count"] + 1
            metrics = self._last_room_metrics.get("per_room", {})
            findings = report.get("psychology_findings") or {}
            last_killed_room = self.last_killed_room
            new_snapshot: Dict[int, Dict[str, Any]] = {}
            for room_id in ROOM_ORDER:
                metric = dict(metrics.get(room_id) or {})
                metric.update(self.crowd_intelligence.analyze_room(
                    room_id,
                    metric,
                    self._round_tick_history.get(issue_id, deque()),
                    self.base_bet,
                    min(.50, self.max_bet_multiplier),
                ))
                metrics[room_id] = metric
                composite_risk = max(
                    0.0, min(95.0, float(metric.get("composite_risk_score", 95.0)))
                )
                ws_risk = max(
                    0.0, min(95.0, float(metric.get("house_risk_score", composite_risk)))
                )
                final_rate = None

                previous = scan["prev_snapshot"].get(room_id)
                previous_ema = scan["ema_risk_by_room"].get(room_id, composite_risk)
                ema_risk = (
                    0.60 * composite_risk + 0.40 * previous_ema
                    if previous is not None else composite_risk
                )
                risk_delta = (
                    composite_risk - previous["composite_risk_score"]
                    if previous is not None else 0.0
                )
                baseline_risk = scan["baseline_risk_by_room"].get(room_id, composite_risk)
                risk_slope = (
                    (composite_risk - baseline_risk) / max(1, scan_count - 1)
                    if scan_count > 1 else 0.0
                )
                bet_share = float(metric.get("bet_share", 0.0))
                bet_share_jump = (
                    bet_share - previous["bet_share"] if previous is not None else 0.0
                )
                tags = list(metric.get("tags", []))
                if bet_share >= 0.30:
                    tags.append("HIGH_BET")
                if risk_delta > 4.0 or risk_slope > 4.0:
                    tags.append("HEATING")
                elif risk_delta < -4.0 or risk_slope < -4.0:
                    tags.append("COOLING")

                good = bool(
                    ws_risk <= PsychologyBehaviorAI.SAFE_ROOM_RISK_LIMIT
                    and composite_risk <= 25.0
                    and not any(tag in tags for tag in (
                        "WHALE", "FOMO", "POST_KILL", "EMPTY_OR_DUST_ROOM",
                        "SELF_SOLO_TARGET", "SELF_WHALE_RISK",
                    ))
                    and 0.04 <= bet_share <= 0.22
                    and (
                        scan_count < 2
                        or (bet_share_jump < 0.05 and risk_delta <= 4.0)
                    )
                )
                good_streak = (
                    scan["good_streak_by_room"].get(room_id, 0) + 1 if good else 0
                )
                if good:
                    tags.append("GOOD")
                if (
                    risk_delta < -0.01 or risk_slope < -0.01
                ) and "COOLING" not in tags:
                    tags.append("COOLING")
                if (
                    risk_delta > 0.01 or risk_slope > 0.01
                ) and "HEATING" not in tags:
                    tags.append("HEATING")

                player_share = float(metric.get("player_share", 0.0))
                divergence = float(metric.get("divergence", 0.0))
                whale_zscore = float(metric.get("whale_zscore_robust", 0.0))
                final_rate_value = 0.0
                new_snapshot[room_id] = {
                    "room_id": room_id,
                    "ws_risk_score": round(ws_risk, 2),
                    "composite_risk_score": round(composite_risk, 2),
                    "ema_risk_score": round(ema_risk, 2),
                    "effective_risk": round(0.65 * composite_risk + 0.35 * ema_risk, 2),
                    "safety_score": round(100.0 - (0.65 * composite_risk + 0.35 * ema_risk), 1),
                    "risk_delta_prev": round(risk_delta, 2),
                    "risk_slope": round(risk_slope, 2),
                    "good_streak": good_streak,
                    "bet_share": round(bet_share, 4),
                    "player_share": round(player_share, 4),
                    "divergence": round(divergence, 4),
                    "whale_zscore": round(whale_zscore, 3),
                    "final_rate": round(final_rate_value, 2),
                    "tags": tags,
                    "good": good,
                    "reason": (
                        "Phòng đạt tiêu chí WS an toàn, không co cụm hoặc FOMO"
                        if good else
                        "Phòng có tín hiệu tập trung, FOMO, dòng tiền nóng hoặc risk cao"
                    ),
                }

                scan["ema_risk_by_room"][room_id] = ema_risk
                scan["good_streak_by_room"][room_id] = good_streak
                if scan_count == 1:
                    scan["baseline_risk_by_room"][room_id] = composite_risk

            scan["prev_snapshot"] = {
                room_id: {
                    "composite_risk_score": item["composite_risk_score"],
                    "bet_share": item["bet_share"],
                }
                for room_id, item in new_snapshot.items()
            }
            scan["scan_count"] = scan_count
            scan["prev_ws_tick_count"] = ws_tick_count

            last_killed_metrics = (
                new_snapshot.get(last_killed_room)
                if last_killed_room in ROOM_ORDER else None
            )
            last_kill_extreme = bool(
                last_killed_metrics
                and (
                    last_killed_metrics["player_share"] >= 0.25
                    or last_killed_metrics["bet_share"] >= 0.25
                    or (
                        last_killed_metrics["player_share"] <= 0.04
                        and last_killed_metrics["bet_share"] <= 0.04
                    )
                )
            )

            def rank_key(item: Dict[str, Any]):
                tags = set(item["tags"])
                is_heating = item["risk_slope"] > 0 and item["risk_delta_prev"] > 0
                is_flagged = bool(tags.intersection({"WHALE", "FOMO", "POST_KILL"}))
                killed_penalty = int(
                    last_killed_room in ROOM_ORDER
                    and item["room_id"] == last_killed_room
                    and last_kill_extreme
                )
                room_rotation = (
                    item["room_id"] - (issue_id % len(ROOM_ORDER)) - 1
                ) % len(ROOM_ORDER)
                return (
                    item["effective_risk"],
                    int(is_flagged),
                    int(is_heating),
                    item["bet_share"],
                    abs(item["divergence"]),
                    item["whale_zscore"],
                    killed_penalty,
                    abs(item["player_share"] - 0.125),
                    room_rotation,
                )

            ranking = sorted(new_snapshot.values(), key=rank_key)
            good_rooms = [item["room_id"] for item in ranking if item["good"]]
            best = ranking[0] if ranking else None
            median_risk = (
                (ranking[3]["effective_risk"] + ranking[4]["effective_risk"]) / 2.0
                if len(ranking) >= 5 else
                ranking[len(ranking) // 2]["effective_risk"] if ranking else 0.0
            )
            safety_edge = median_risk - best["effective_risk"] if best else 0.0
            best_heating = bool(
                best and best["risk_slope"] > 0 and best["risk_delta_prev"] > 0
            )
            all_unfavorable = bool(
                not good_rooms
                or (best and best["effective_risk"] > 25.0)
                or (
                    safety_edge < 4.0
                    and findings.get("late_tick_instability") == "HIGH"
                )
                or (best_heating and safety_edge < 4.0)
            )
            scan.update({
                "room_ranking": ranking,
                "good_room_ids": good_rooms,
                "tracking_best_room_id": best["room_id"] if best else None,
                "all_rooms_unfavorable": all_unfavorable,
                "safety_edge_vs_median": round(safety_edge, 2),
                "multi_tick_shift": (
                    f"{best['room_id']} risk {best['risk_delta_prev']:+.1f}, "
                    f"slope {best['risk_slope']:+.1f}"
                    if best else "Chưa đủ snapshot WS để so sánh đa tick"
                ),
            })

        ai_stats = self.ai_skip_auto_wins + self.ai_skip_auto_losses
        ai_win_rate = self.ai_skip_auto_wins / ai_stats if ai_stats else 0.0
        findings = report.get("psychology_findings") or {}
        room_metrics = self._last_room_metrics.get("per_room", {})
        total_players = sum(int(item.get("players", 0) or 0) for item in room_metrics.values())
        total_bet = sum(float(item.get("bet", 0.0) or 0.0) for item in room_metrics.values())
        ws_age = findings.get("ws_data_age_s")
        hard_blockers = []
        if getattr(self, "cooldown_rounds_remaining", 0) > 0:
            hard_blockers.append("COOLING_DOWN")
        if self.auto_bet_paused:
            hard_blockers.append("AUTOBET_PAUSED")
        if not self.ws_connected or ws_age is None or float(ws_age) > WS_STATS_STALE_AFTER_S:
            hard_blockers.append("WS_DATA_STALE")
        if count_down is None:
            hard_blockers.append("COUNTDOWN_UNKNOWN")
        if self.current_balance is None:
            hard_blockers.append("BALANCE_UNKNOWN")
        elif self.current_balance <= 0:
            hard_blockers.append("BALANCE_EMPTY")
        if self.stop_loss > 0 and (
            self.current_balance is None
            or self.current_balance <= self.stop_loss * 1.05
        ):
            hard_blockers.append("STOP_LOSS_NEAR")
        if (
            self.capital_preservation_threshold < 0
            and self.total_profit <= self.capital_preservation_threshold
        ):
            hard_blockers.append("CAPITAL_PRESERVATION")
        if total_players <= 0 or total_bet <= 0:
            hard_blockers.append("ROOM_STATE_EMPTY")

        ranking = scan["room_ranking"]
        good_rooms = scan["good_room_ids"]
        min_good_streak = (
            3 if count_down is not None and count_down > FINAL_LATE_SHOCK_WINDOW_S
            else 2
        )
        stable_good = [
            item for item in ranking
            if item["room_id"] in good_rooms
            and item["good_streak"] >= min_good_streak
        ]
        scan_action = "SCAN_CONTINUE"
        keep_scanning = True
        wait_for_tick = True
        decision = "WAIT_SCAN"
        target = None
        stake_multiplier = 0.0
        red_flags = list(report.get("red_flags") or [])
        thesis = "Chưa có phòng GOOD ổn định; tiếp tục theo dõi tick WS mới."

        if hard_blockers:
            scan_action = "SCAN_CONTINUE"
            keep_scanning = True
            wait_for_tick = True
            decision = "WAIT_SCAN"
            red_flags.extend(hard_blockers)
            thesis = (
                "Tiếp tục cập nhật phân tích live; chưa thể cược do điều kiện an toàn: "
                f"{', '.join(hard_blockers)}."
            )
        elif count_down is not None and count_down <= 10:
            scan_action = "SCAN_ANALYSIS_ONLY"
            keep_scanning = True
            wait_for_tick = True
            decision = "WAIT_SCAN"
            red_flags.append("BETTING_WINDOW_CLOSED")
            thesis = (
                f"Cửa sổ cược đã đóng ({count_down:.1f}s); tiếp tục phân tích WS live "
                "đến hết ván, không gửi cược."
            )
        elif (
            total_players >= 10
            and stable_good
            and not scan["all_rooms_unfavorable"]
        ):
            scan_action = "LOCK_GOOD_ROOM"
            keep_scanning = False
            wait_for_tick = False
            decision = "PLAY"
            target = stable_good[0]
            stake_multiplier = 0.50 if target["effective_risk"] <= 20.0 else 0.40
            thesis = (
                f"Phòng {target['room_id']} đạt GOOD ổn định {target['good_streak']} tick; "
                f"effective risk {target['effective_risk']:.1f}, chốt trước mốc khóa."
            )
        elif (
            count_down is not None
            and 10.8 <= count_down <= AI_SKIP_FALLBACK_COUNTDOWN_S
        ):
            scan_action = "COMMIT_BEST_AT_CUTOFF"
            keep_scanning = False
            wait_for_tick = False
            decision = "PLAY"
            target = ranking[0] if ranking else None
            if (
                getattr(self, "allow_skip_extreme", False)
                and target
                and target["effective_risk"] > 60.0
            ):
                scan_action = "HARD_SKIP"
                keep_scanning = False
                wait_for_tick = False
                decision = "SKIP"
                target = None
                red_flags.append("ALLOW_SKIP_EXTREME")
                thesis = "Phòng tốt nhất vẫn >60 rủi ro; --skip-extreme yêu cầu bỏ cược."
            if target:
                red_flags.append("NO_GOOD_ROOM_FALLBACK")
                ai_underperforming = ai_stats >= 10 and ai_win_rate < 0.78
                if ai_underperforming:
                    red_flags.append("AI_SKIP_AUTO_UNDERPERFORMING")
                risk = target["effective_risk"]
                stake_multiplier = (
                    0.45 if risk <= 25.0 else
                    0.30 if risk <= 40.0 else
                    0.20 if risk <= 55.0 else 0.15
                )
                if risk > 55.0:
                    red_flags.append("EXTREME_RISK_FORCED_PICK")
                if ai_underperforming or self.is_fallback_mode:
                    stake_multiplier = min(0.25, max(0.10, stake_multiplier * 0.5))
                thesis = (
                    f"Không có phòng đạt chuẩn trước mốc {AI_SKIP_FALLBACK_COUNTDOWN_S:.0f}s; "
                    f"chọn phòng {target['room_id']} có risk thấp nhất "
                    f"({target['effective_risk']:.1f}) theo xếp hạng đa tick, cược phòng thủ."
                )
            else:
                scan_action = "HARD_SKIP"
                decision = "SKIP"
                red_flags.append("NO_ROOM_RANKING")
                thesis = "Không có xếp hạng phòng hợp lệ tại cutoff; bỏ cược."
        elif count_down is not None and count_down <= 13:
            scan_action = "HARD_SKIP"
            keep_scanning = False
            wait_for_tick = False
            decision = "SKIP"
            red_flags.append("COMMIT_CUTOFF_MISSED")
            thesis = "Đã qua cửa sổ commit an toàn; bỏ cược thay vì gửi lệnh sát khóa."

        scan["scan_action"] = scan_action
        scan["keep_scanning"] = keep_scanning
        report.update({
            "scan_count": scan["scan_count"],
            "prev_ws_tick_count": previous_ws_tick_count,
            "current_ws_tick_count": ws_tick_count,
            "count_down_now": count_down,
            "commit_cutoff_countdown": AI_SKIP_FALLBACK_COUNTDOWN_S,
            "all_rooms_unfavorable": scan["all_rooms_unfavorable"],
            "good_room_ids": good_rooms,
            "room_safety_ranking": ranking,
            "safety_edge_vs_median": scan.get("safety_edge_vs_median", 0.0),
            "tracking_best_room_id": scan.get("tracking_best_room_id"),
            "scan_history": {
                "baseline_risk_by_room": scan["baseline_risk_by_room"],
                "prev_snapshot": scan["prev_snapshot"],
                "ema_risk_by_room": {
                    str(room_id): round(value, 2)
                    for room_id, value in scan["ema_risk_by_room"].items()
                },
                "good_streak_by_room": {
                    str(room_id): streak
                    for room_id, streak in scan["good_streak_by_room"].items()
                },
            },
            "scan_action": scan_action,
            "keep_scanning": keep_scanning,
            "wait_for_new_ws_tick": wait_for_tick,
            "min_tick_delta": 1 if wait_for_tick else 0,
            "wait_seconds_hint": 0.5 if wait_for_tick else 0.0,
            "decision": decision,
            "recommended_ai_to_follow": (
                "Psychology AI (AI_SKIP_AUTO)" if decision == "PLAY" else "SKIP"
            ),
            "override_room_id": target["room_id"] if target else None,
            "stake_multiplier": round(min(stake_multiplier, 0.50), 4),
            "behavioral_thesis": thesis,
            "loss_risk_pct": round(float(report.get("behavioral_risk_score", 0.0)), 1),
            "loss_risk_basis": "WS behavioral risk index; not a calibrated loss probability.",
            "red_flags": list(dict.fromkeys(red_flags)),
            "psychology_findings": {
                **findings,
                "multi_tick_shift": scan.get("multi_tick_shift", ""),
            },
            "model_trust_audit": {
                **(report.get("model_trust_audit") or {}),
                "ai_skip_auto_win_rate": round(ai_win_rate, 4),
            },
            "ai_skip_auto_hard_blockers": hard_blockers,
        })

        if target and scan_action in {"LOCK_GOOD_ROOM", "COMMIT_BEST_AT_CUTOFF"}:
            current_room_id = report.get("ai_candidate_room_id")
            current_metric = next(
                (item for item in ranking if item["room_id"] == current_room_id),
                ranking[0] if ranking else target,
            )
            return {
                "from_room_id": current_metric["room_id"],
                "from_risk_score": current_metric["effective_risk"],
                "to_room_id": target["room_id"],
                "to_risk_score": target["effective_risk"],
                "mode": "AI_SKIP_AUTO",
                "scan_action": scan_action,
                "stake_multiplier": report["stake_multiplier"],
            }
        return None

    def get_synced_countdown(self) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
        """Return (raw_countdown, smooth_synced_countdown, initial_countdown, ws_age_seconds) synced with WS."""
        with self._state_lock:
            try:
                raw_cd = float(self.count_down) if self.count_down is not None else None
            except (TypeError, ValueError):
                raw_cd = None
            initial_cd = self.ws_initial_countdown
            cd_ts = self.ws_countdown_ts
            ws_state = (self.ws_state or "").lower()

        if raw_cd is None:
            return None, None, initial_cd, None
        now = time.time()
        age = max(0.0, now - cd_ts) if cd_ts is not None else 0.0
        if ws_state == "pending" and initial_cd is not None and raw_cd >= initial_cd:
            effective_cd = float(raw_cd)
        else:
            effective_cd = max(0.0, float(raw_cd) - age)
        return raw_cd, effective_cd, initial_cd, age

    def get_ui_snapshot(self) -> Dict[str, Any]:
        """Build a thread-safe snapshot of WS telemetry, 8-room metrics, AI audit, and account state."""
        with self._state_lock:
            now = time.time()
            raw_cd, effective_cd, initial_cd, _ = self.get_synced_countdown()
            elapsed = (now - self.issue_start_ts) if self.issue_start_ts is not None else 0.0
            last_msg_age = max(0.0, now - self.last_msg_ts) if self.last_msg_ts else None
            last_stat_age = max(0.0, now - self.ws_last_stat_ts) if self.ws_last_stat_ts else None

            audit = self._live_preview_report
            is_official = False

            state = {rid: dict(self.room_state.get(rid, {})) for rid in ROOM_ORDER}
            total_players = sum(max(0, int(room.get("players", 0) or 0)) for room in state.values())
            total_bet = sum(max(0.0, float(room.get("bet", 0) or 0)) for room in state.values())
            metrics_cache = dict(self._last_room_metrics) if self._last_room_metrics else {}
            per_room_cached = metrics_cache.get("per_room", {})
            rate_map = metrics_cache.get("rate_map", {})
            trend_map = metrics_cache.get("trends", {})

            avg_bets = {}
            player_shares = {}
            bet_shares = {}
            divergences = {}
            for rid in ROOM_ORDER:
                players = max(0, int(state[rid].get("players", 0) or 0))
                bet = max(0.0, float(state[rid].get("bet", 0) or 0))
                player_shares[rid] = players / total_players if total_players else 0.0
                bet_shares[rid] = bet / total_bet if total_bet else 0.0
                avg_bets[rid] = bet / players if players else 0.0
                divergences[rid] = bet_shares[rid] - player_shares[rid]

            avg_vals = list(avg_bets.values())
            avg_mean = sum(avg_vals) / len(avg_vals) if avg_vals else 0.0
            avg_std = math.sqrt(sum((v - avg_mean) ** 2 for v in avg_vals) / len(avg_vals)) if avg_vals else 0.0
            populated_avg = [v for v in avg_vals if v > 0]
            median_avg = float(np.median(populated_avg)) if populated_avg else 0.0
            mad = float(np.median([abs(v - median_avg) for v in populated_avg])) if populated_avg else 0.0

            target_rid = audit.get("override_room_id") if audit and audit.get("decision") == "PLAY" else None
            rooms_out = []
            for rid in ROOM_ORDER:
                players = max(0, int(state[rid].get("players", 0) or 0))
                bet = max(0.0, float(state[rid].get("bet", 0) or 0))
                influx = int(state[rid].get("player_influx", 0) or 0)
                zscore = (
                    0.6745 * (avg_bets[rid] - median_avg) / mad
                    if mad > 0 else
                    ((avg_bets[rid] - median_avg) / max(1e-9, median_avg) if median_avg > 0 else 0.0)
                )
                cached_r = per_room_cached.get(rid, {})
                risk_score = cached_r.get("composite_risk_score", 0.0)
                is_whale = divergences[rid] >= 0.08 and zscore >= 1.8
                is_fomo = players >= 2 and bet > 0 and divergences[rid] <= -0.05
                td, iso, since_kill = trend_map.get(rid, (0.0, False, 0))
                rooms_out.append({
                    "room_id": rid,
                    "name": ROOM_NAMES[rid],
                    "players": players,
                    "bet": bet,
                    "player_influx": influx,
                    "bet_influx": float(state[rid].get("bet_influx", 0.0) or 0.0),
                    "avg_bet": avg_bets[rid],
                    "player_share": player_shares[rid],
                    "bet_share": bet_shares[rid],
                    "divergence": divergences[rid],
                    "whale_zscore": zscore,
                    "final_rate": rate_map.get(rid),
                    "trend_diff": td,
                    "is_overdue": bool(iso),
                    "since_kill": since_kill,
                    "risk_score": risk_score,
                    "house_risk_score": float(cached_r.get("house_risk_score", 0.0)),
                    "projected_room_share": float(cached_r.get("projected_room_share", 0.0)),
                    "tags": list(cached_r.get("tags", [])),
                    "bet_share_jump": float(cached_r.get("bet_share_jump", 0.0)),
                    "is_whale": is_whale,
                    "is_fomo": is_fomo,
                    "is_last_killed": (rid == self.last_killed_room),
                    "is_target": (rid == target_rid),
                })

            ai_labels = {
                "house": "House AI (Nhà cái)",
                "gambler": "Gambler AI (Con bạc)",
                "skip": "Skip AI (+Nhà cái)",
                "arbiter": "Arbiter AI (Chốt cược)",
            }
            bq = metrics_cache.get("branch_quality", {})
            choices_map = metrics_cache.get("choices_by_ai", self.pending_choices)
            ai_branches = []
            for key in ("house", "gambler", "skip", "arbiter"):
                st = self.stats[key]
                games = int(st.get("games", 0))
                wins = int(st.get("wins", 0))
                win_rate = (wins / games) if games else 0.0
                loss_streak = int(st.get("loss_streak", 0))
                choice_name = choices_map.get(key) or "N/A"
                trusted = bq.get(key, {}).get("trusted", False)
                if choice_name == "N/A":
                    status_text = "N/A (0 trọng số)"
                elif loss_streak >= 2:
                    status_text = "THUA LIÊN TIẾP (0)"
                elif key in ("house", "gambler"):
                    status_text = f"Saved {st.get('saved_losses', 0)} | Né {st.get('avoid_accuracy', 0.0):.0%}"
                elif trusted:
                    status_text = "TIN CẬY"
                else:
                    status_text = "THEO DÕI"
                ai_branches.append({
                    "key": key,
                    "label": ai_labels[key],
                    "choice": choice_name,
                    "games": games,
                    "wins": wins,
                    "win_rate": win_rate,
                    "streak": int(st.get("streak", 0)),
                    "loss_streak": loss_streak,
                    "trusted": bool(trusted),
                    "status_text": status_text,
                })

            total_abs_influx = sum(abs(int(r.get("player_influx", 0) or 0)) for r in state.values())
            live_influx_ratio = total_abs_influx / total_players if total_players else 0.0
            live_hhi = sum(s ** 2 for s in bet_shares.values())
            live_entropy = (
                -sum(s * math.log(s) for s in bet_shares.values() if s > 0) / math.log(8)
                if total_bet > 0 else 0.0
            )

            return {
                "ws": {
                    "connected": self.ws_connected,
                    "state": self.ws_state or "unknown",
                    "rtt_ms": self.ws_rtt_ms,
                    "last_heartbeat_age_s": (
                        max(0.0, now - self.ws_last_heartbeat_ts)
                        if self.ws_last_heartbeat_ts is not None else None
                    ),
                    "server_time": self.ws_server_time,
                    "tick_count": self.ws_tick_count,
                    "last_msg_age_s": last_msg_age,
                    "last_stat_age_s": last_stat_age,
                    "countdown": raw_cd,
                    "effective_countdown": effective_cd,
                    "initial_countdown": initial_cd,
                    "total_players": self.ws_total_players or total_players,
                    "total_bet": self.ws_total_bet or total_bet,
                },
                "round": {
                    "issue_id": self.issue_id,
                    "round_index": self.round_index,
                    "elapsed": elapsed,
                    "prediction_locked": self.prediction_locked,
                    "last_killed_room": self.last_killed_room,
                    "killed_room": self.killed_room,
                    "is_fallback_mode": self.is_fallback_mode,
                    "round_phase": audit.get("round_phase", "LOCKED_ANALYSIS_ONLY") if audit else "LOCKED_ANALYSIS_ONLY",
                },
                "account": {
                    "user_id": self.USER_ID,
                    "currency": self.selected_currency_unit,
                    "base_bet": self.base_bet,
                    "current_balance": self.current_balance,
                    "starting_balance": self.starting_balance,
                    "total_profit": self.total_profit,
                    "win_streak": self.win_streak,
                    "lose_streak": self.lose_streak,
                    "max_win_streak": self.max_win_streak,
                    "max_lose_streak": self.max_lose_streak,
                    "ai_skip_auto_wins": self.ai_skip_auto_wins,
                    "ai_skip_auto_losses": self.ai_skip_auto_losses,
                    "ai_skip_auto_total": self.ai_skip_auto_wins + self.ai_skip_auto_losses,
                    "ai_skip_auto_win_rate": (
                        self.ai_skip_auto_wins / (self.ai_skip_auto_wins + self.ai_skip_auto_losses)
                        if self.ai_skip_auto_wins + self.ai_skip_auto_losses else 0.0
                    ),
                    "arbiter_wins": self.stats["arbiter"]["wins"],
                    "arbiter_losses": self.stats["arbiter"]["losses"],
                    "arbiter_saved": self.stats["arbiter"]["saved_losses"],
                    "session_elapsed_min": max(0.0, (now - self.session_start_ts) / 60.0),
                    "drawdown_pct": max(
                        0.0,
                        ((self.peak_balance or self.current_balance or 0.0)
                         - (self.current_balance or self.peak_balance or 0.0))
                        / max(1e-9, self.peak_balance or 1.0) * 100.0,
                    ),
                    "auto_bet_paused": self.auto_bet_paused,
                    "stop_loss": self.stop_loss,
                    "capital_preservation_threshold": self.capital_preservation_threshold,
                    "max_bet_multiplier": self.max_bet_multiplier,
                    "cooldown_rounds_remaining": getattr(self, "cooldown_rounds_remaining", 0),
                    "max_session_drawdown_pct": getattr(self, "max_session_drawdown_pct", None),
                },
                "rooms": rooms_out,
                "metrics": {
                    "hhi_bet": metrics_cache.get("hhi_bet", live_hhi),
                    "entropy_bet": metrics_cache.get("entropy_bet", live_entropy),
                    "clustering": metrics_cache.get("clustering", 0.0),
                    "cycle_score": metrics_cache.get("cycle_score", 0.0),
                    "cycle_length": metrics_cache.get("cycle_length", 0),
                    "alternating": metrics_cache.get("alternating", 0.0),
                    "low_volatility": metrics_cache.get("low_volatility", 0.0),
                    "influx_ratio": metrics_cache.get("influx_ratio", live_influx_ratio),
                    "history_games": metrics_cache.get("history_games", len(self.killer_history)),
                },
                "ai_branches": ai_branches,
                "audit": audit,
                "is_official": is_official,
                "bet_history": list(self.bet_history)[-25:],
                "logs": list(self.ui_logs),
                "bot_alive": not self.stop_flag,
            }

    # --- Các hàm Callback của WebSocket ---
    
    def _extract_issue_id(self, d: Dict[str, Any]) -> Optional[int]:
        # (Giữ nguyên logic từ bumx.py)
        if not isinstance(d, dict): return None
        possible = []
        for key in ("issue_id", "issueId", "issue", "id"):
            v = d.get(key)
            if v is not None: possible.append(v)
        if isinstance(d.get("data"), dict):
            for key in ("issue_id", "issueId", "issue", "id"):
                v = d["data"].get(key)
                if v is not None: possible.append(v)
        for p in possible:
            try: return int(p)
            except Exception:
                try: return int(str(p))
                except Exception: continue
        return None

    def _extract_ws_countdown(self, data: Dict[str, Any]) -> Optional[float]:
        """Extract countdown seconds from WS payloads including user_cnt_countdown."""
        if not isinstance(data, dict):
            return None
        candidates = []
        for key in ("user_cnt_countdown", "count_down", "countDown", "countdown", "count"):
            if data.get(key) is not None:
                candidates.append(data.get(key))
        inner = data.get("data")
        if isinstance(inner, dict):
            for key in ("user_cnt_countdown", "count_down", "countDown", "countdown", "count"):
                if inner.get(key) is not None:
                    candidates.append(inner.get(key))
        for val in candidates:
            try:
                countdown = float(val)
                if math.isfinite(countdown) and countdown >= 0:
                    return countdown
            except (TypeError, ValueError):
                continue
        return None

    def _apply_ws_countdown(self, count_val: Optional[float]):
        """Synchronize countdown state with incoming WebSocket frames."""
        if count_val is None:
            return
        now = time.time()
        previous = self.count_down
        if previous is not None and count_val > previous:
            return
        self.count_down = count_val
        # Repeated WS snapshots contain the same countdown. Keep the original
        # frame timestamp so the UI decreases smoothly instead of resetting to
        # the value on every frame.
        if previous != count_val or self.ws_countdown_ts is None:
            self.ws_countdown_ts = now
        if self.ws_initial_countdown is None or count_val > self.ws_initial_countdown:
            self.ws_initial_countdown = count_val
        if count_val <= 11.5:
            issue_id = int(self.issue_id or 0)
            if issue_id and issue_id not in self._prelock_snapshots:
                self.prediction_locked = True
                metrics = {}
                flags_by_room = {}
                for rid in ROOM_ORDER:
                    rs = self.room_state.get(rid, {})
                    analyzed = self._last_room_metrics.get("per_room", {}).get(rid, {})
                    players = int(rs.get("players", 0) or 0)
                    bet = float(rs.get("bet", 0.0) or 0.0)
                    successful = any(
                        int(b.get("issue", -1)) == issue_id
                        and int(b.get("room", -1)) == rid
                        and bool(b.get("placed"))
                        for b in self.bet_history
                    )
                    tags = list(analyzed.get("tags", []))
                    metrics[rid] = {
                        "players": players,
                        "bet": bet,
                        "bet_share": bet / max(1e-9, float(self.ws_total_bet)),
                        "player_share": players / max(1, int(self.ws_total_players)),
                        "avg_bet": rs.get("avg_bet", 0.0),
                        "whale_zscore_robust": analyzed.get("whale_zscore_robust", rs.get("whale_zscore", 0.0)),
                        "is_whale": rid in getattr(self, "_last_whale_rooms", set()),
                        "is_fomo": rid in getattr(self, "_last_fomo_rooms", set()),
                        "is_thin": players <= 1 or bet <= 0,
                        "is_late_snipe": rid in getattr(self, "_last_late_snipe_rooms", set()),
                        "is_last_killed": rid == self.last_killed_room,
                        "is_self_room": rid == self.predicted_room or successful,
                        "flags": tags,
                    }
                    flags_by_room[rid] = tags
                placed_bet = next((
                    b for b in reversed(self.bet_history)
                    if int(b.get("issue", -1)) == issue_id and b.get("placed")
                ), {})
                snapshot = {
                    "issue_id": issue_id,
                    "room_metrics": metrics,
                    "user_bet_room_id": placed_bet.get("room", self.predicted_room),
                    "user_bet_amount": float(placed_bet.get("amount", 0.0) or 0.0),
                    "flags": flags_by_room,
                }
                with self._state_lock:
                    self._prelock_snapshots[issue_id] = snapshot
                try:
                    with sqlite3.connect(DATABASE_PATH) as conn:
                        conn.execute(
                            """INSERT OR REPLACE INTO ws_prelock_snapshots
                               (issue_id,asset_type,room_metrics_json,killed_room_id,
                                user_bet_room_id,user_bet_amount,flags_json,ts)
                               VALUES (?,?,?,?,?,?,?,?)""",
                            (str(issue_id), self.selected_currency_unit,
                             json.dumps(metrics), None,
                             snapshot["user_bet_room_id"],
                             snapshot["user_bet_amount"],
                             json.dumps(flags_by_room), datetime.now(tz).isoformat())
                        )
                except sqlite3.Error as exc:
                    logger.error(f"Failed to persist prelock snapshot: {exc}")

    def on_ws_open(self, ws):
        with self._state_lock:
            self._ws["ws"] = ws
            self.ws_connected = True
            self.ws_state = "connected"
            self.last_msg_ts = time.time()
        self.notify("🤖[GameBot] ĐÃ KẾT NỐI DỮ LIỆU GAME.")
        try:
            payload = {"msg_type": "handle_enter_game", "asset_type": self.selected_currency_unit, "user_id": self.USER_ID, "user_secret_key": self.SECRET_KEY}
            ws.send(json.dumps(payload))
            self._hb_sent_ts = time.time()
            ws.send(json.dumps({"msg_type": "heartbeat"}))
        except Exception as e:
            logger.error(f"on_open send error: {e}")

    def _background_fetch_balance_after_result(self):
        try:
            self.fetch_balances_3games()
        except Exception:
            pass

    def _mark_bet_result_from_issue(self, res_issue: Optional[int], krid: int):
        if res_issue is None:
            return None
        rec = None
        for b in reversed(self.bet_history):
            try:
                if int(b.get("issue")) == int(res_issue) and b.get("placed"):
                    rec = b
                    break
            except Exception:
                continue
        if rec is None:
            self.log_debug(f"No placed bet found for issue {res_issue} — skip result marking.")
            return None

        if rec.get("result") != "Đang":
            return rec

        try:
            placed_room = int(rec.get("room"))
            if placed_room == int(krid):
                rec["result"] = "Thua"
                rec["delta"] = -float(rec.get("amount", 0.0))
                if rec.get("strategy") == "skip":
                    self.ai_skip_auto_losses += 1
                self.lose_streak += 1
                self.win_streak = 0
                if self.lose_streak > self.max_lose_streak:
                    self.max_lose_streak = self.lose_streak
                if self.lose_streak >= 2:
                    self.cooldown_rounds_remaining = 4 if self.lose_streak >= 3 else 2
            else:
                rec["result"] = "Thắng"
                if rec.get("strategy") == "skip":
                    self.ai_skip_auto_wins += 1
                # Không suy ra thưởng cố định 7x. Ưu tiên chênh lệch số dư thực tế,
                # nếu chưa có dữ liệu thì đánh dấu để cập nhật sau khi fetch wallet.
                before = rec.get("balance_before")
                after = rec.get("balance_after")
                rec["balance_diff_delta"] = (
                    float(after) - float(before)
                    if before is not None and after is not None
                    else "pending_balance_diff"
                )
                rec["delta"] = rec["balance_diff_delta"]
                rec["theoretical_pool_delta"] = None
                self.win_streak += 1
                self.lose_streak = 0
                self.cooldown_rounds_remaining = 0
                if self.win_streak > self.max_win_streak:
                    self.max_win_streak = self.win_streak
            return rec # Trả về record để thông báo
        except Exception as e:
            self.log_debug(f"_mark_bet_result_from_issue err: {e}")
            return None

    def on_ws_message(self, ws, message):
        now_ts = time.time()
        self.last_msg_ts = now_ts
        try:
            if isinstance(message, bytes):
                try: message = message.decode("utf-8", errors="replace")
                except Exception: message = str(message)
            data = None
            try: data = json.loads(message)
            except Exception:
                try: data = json.loads(message.replace("'", '"'))
                except Exception:
                    self.log_debug(f"on_message non-json: {str(message)[:200]}")
                    return
            if isinstance(data, dict) and isinstance(data.get("data"), str):
                try:
                    inner = json.loads(data.get("data"))
                    merged = dict(data)
                    merged.update(inner)
                    data = merged
                except Exception: pass
            if not isinstance(data, dict):
                return
            
            msg_type = str(data.get("msg_type") or data.get("type") or "")
            if msg_type in ("notify_heartbeat", "heartbeat", "pong"):
                with self._state_lock:
                    self.ws_connected = True
                    self.ws_last_heartbeat_ts = now_ts
                    server_ms = data.get("server_time") or data.get("timestamp") or data.get("time")
                    if isinstance(server_ms, (int, float)):
                        value = float(server_ms)
                        self.ws_server_time = value / 1000.0 if value > 100000000000 else value
                    if self._hb_sent_ts is not None:
                        self.ws_rtt_ms = round(max(0.0, (now_ts - self._hb_sent_ts) * 1000.0), 1)
                return

            new_issue = self._extract_issue_id(data)
            message_asset_type = (data.get("asset_type") or "").upper()
            if message_asset_type and message_asset_type != self.selected_currency_unit:
                logger.debug(f"Ignored WS message: asset_type ({message_asset_type}) != {self.selected_currency_unit}")
                return

            if msg_type == "notify_issue_stat" or "issue_stat" in msg_type:
                rooms = data.get("rooms") or []
                if not rooms and isinstance(data.get("data"), dict):
                    rooms = data["data"].get("rooms", [])

                rooms_by_id: Dict[int, Dict[str, Any]] = {}
                for rm in (rooms or []):
                    try:
                        rid = int(rm.get("room_id") or rm.get("roomId") or rm.get("id"))
                        if rid in ROOM_ORDER:
                            rooms_by_id[rid] = rm
                    except Exception as e:
                        logger.warning(f"Error processing room stat: {e} | data: {rm}")

                is_new_issue = False
                with self._state_lock:
                    self.ws_connected = True
                    if new_issue is not None and new_issue != self.issue_id:
                        is_new_issue = True
                        first_observed_issue = self.issue_id is None
                        initial_countdown_hint = self._extract_ws_countdown(data)
                        self.issue_id = new_issue
                        self.issue_start_ts = now_ts
                        self.issue_joined_midround = bool(
                            first_observed_issue
                            and (
                                initial_countdown_hint is None
                                or initial_countdown_hint <= OBSERVE_FIRST_SECONDS
                            )
                        )
                        self.round_index += 1
                        self.count_down = None
                        self.ws_countdown_ts = None
                        self.ws_initial_countdown = None
                        self.ws_state = None
                        self.killed_room = None
                        self.prediction_locked = False
                        self.predicted_room = None
                        self._live_preview_report = None
                        self._last_analyze_ts = 0.0
                        self.pending_choices = {
                            'house': None, 'gambler': None, 'skip': None,
                            'arbiter': None, 'user_choice': None
                        }
                        self._baseline_tick = None
                        self._tick_at_30s_elapsed = None
                        self._tick_at_18s_cd = None
                        self.room_state = {
                            r: {"players": 0, "bet": 0.0, "player_influx": 0,
                                "last_players": 0, "avg_bet": 0.0,
                                "bet_influx": 0.0, "avg_bet_delta": 0.0}
                            for r in ROOM_ORDER
                        }
                        for r in ROOM_ORDER:
                            self.room_stats[r]["last_players"] = 0
                            self.room_stats[r]["last_bet"] = 0.0
                            self.room_stats[r]["last_influx"] = 0

                    for rid in ROOM_ORDER:
                        rm = rooms_by_id.get(rid)
                        players = int(rm.get("user_cnt") or rm.get("userCount") or 0) if rm else 0
                        bet = float(rm.get("total_bet_amount") or rm.get("totalBet") or rm.get("bet") or 0) if rm else 0.0
                        last_players = 0 if is_new_issue else self.room_state[rid].get("last_players", 0)
                        last_bet = 0.0 if is_new_issue else self.room_state[rid].get("bet", 0.0)
                        last_influx = 0 if is_new_issue else self.room_state[rid].get("player_influx", 0)
                        influx = 0 if is_new_issue else (players - last_players)

                        self.room_state[rid] = {
                            "players": players,
                            "bet": bet,
                            "player_influx": influx,
                            "last_players": players,
                            "avg_bet": bet / players if players > 0 else 0.0,
                            "bet_influx": 0.0 if is_new_issue else bet - last_bet,
                            "avg_bet_delta": (
                                (bet / players if players > 0 else 0.0)
                                - (last_bet / last_players if last_players > 0 else 0.0)
                            ),
                        }
                        self.room_stats[rid]["last_players"] = last_players
                        self.room_stats[rid]["last_bet"] = last_bet
                        self.room_stats[rid]["last_influx"] = last_influx

                    state_val = data.get("state")
                    if state_val is None and isinstance(data.get("data"), dict):
                        state_val = data["data"].get("state")
                    if state_val is not None:
                        self.ws_state = str(state_val)

                    total_p_raw = data.get("user_cnt")
                    self.ws_total_players = (
                        int(total_p_raw) if total_p_raw is not None
                        else sum(self.room_state[r]["players"] for r in ROOM_ORDER)
                    )
                    total_b_raw = data.get("total_bet_amount")
                    self.ws_total_bet = (
                        float(total_b_raw) if total_b_raw is not None
                        else sum(self.room_state[r]["bet"] for r in ROOM_ORDER)
                    )
                    self.ws_last_stat_ts = now_ts
                    self.ws_tick_count += 1
                    ws_tick_count = self.ws_tick_count
                    ws_cd = self._extract_ws_countdown(data)
                    # RoundTickRecorder: snapshot WS sạch, chênh lệch theo tick/baseline.
                    try:
                            avg_values = [
                                float(self.room_state[r].get("avg_bet", 0.0) or 0.0)
                                for r in ROOM_ORDER
                                if int(self.room_state[r].get("players", 0) or 0) > 0
                            ]
                            median_avg = float(np.median(avg_values)) if avg_values else 0.0
                            mad = (
                                float(np.median([abs(v - median_avg) for v in avg_values]))
                                if avg_values else 0.0
                            )
                            previous_tick = self._round_tick_history.get(
                                int(self.issue_id or 0), deque()
                            )
                            previous_total_bet = (
                                float(previous_tick[-1].get("total_bet", 0.0))
                                if previous_tick else float(self.ws_total_bet)
                            )
                            tick = {
                                "tick_no": ws_tick_count,
                                "ts": now_ts,
                                "count_down": ws_cd if ws_cd is not None else self.count_down,
                                "total_players": self.ws_total_players,
                                "total_bet": self.ws_total_bet,
                                "pool_growth_rate": (
                                    (float(self.ws_total_bet) - previous_total_bet)
                                    / max(1e-9, previous_total_bet)
                                ),
                                "hhi_bet": 0.0,
                                "entropy_bet": 0.0,
                                "rooms": {},
                            }
                            total_bet = max(1e-9, float(self.ws_total_bet))
                            total_players = max(1, int(self.ws_total_players))
                            for rid in ROOM_ORDER:
                                rs = self.room_state[rid]
                                players = int(rs.get("players", 0) or 0)
                                bet = float(rs.get("bet", 0.0) or 0.0)
                                avg_bet = float(rs.get("avg_bet", 0.0) or 0.0)
                                player_share = players / total_players
                                bet_share = bet / total_bet
                                if mad > 0:
                                    whale_z = 0.6745 * (avg_bet - median_avg) / mad
                                else:
                                    whale_z = (avg_bet - median_avg) / max(1e-9, median_avg)
                                tick["rooms"][rid] = {
                                    "players": players,
                                    "bet": bet,
                                    "avg_bet": avg_bet,
                                    "player_share": player_share,
                                    "bet_share": bet_share,
                                    "divergence": bet_share - player_share,
                                    "whale_zscore_robust": whale_z,
                                    "player_influx": int(rs.get("player_influx", 0) or 0),
                                    "bet_influx": float(rs.get("bet_influx", 0.0) or 0.0),
                                    "avg_bet_delta": float(rs.get("avg_bet_delta", 0.0) or 0.0),
                                }
                            bet_shares = [tick["rooms"][r]["bet_share"] for r in ROOM_ORDER]
                            tick["hhi_bet"] = sum(x * x for x in bet_shares)
                            entropy = -sum(x * math.log(x) for x in bet_shares if x > 0) / math.log(8)
                            tick["entropy_bet"] = entropy
                            history = self._round_tick_history.setdefault(
                                int(self.issue_id or 0), deque(maxlen=40)
                            )
                            if self._baseline_tick is None and self.ws_total_players >= 6:
                                self._baseline_tick = ws_tick_count
                            if (
                                self._tick_at_30s_elapsed is None
                                and self.issue_start_ts is not None
                                and now_ts - self.issue_start_ts >= OBSERVE_FIRST_SECONDS
                            ):
                                self._tick_at_30s_elapsed = ws_tick_count
                            if self._tick_at_18s_cd is None and ws_cd is not None and ws_cd <= 18:
                                self._tick_at_18s_cd = ws_tick_count
                            tick["baseline_tick"] = self._baseline_tick
                            tick["tick_at_30s_elapsed"] = self._tick_at_30s_elapsed
                            tick["tick_at_18s_cd"] = self._tick_at_18s_cd
                            history.append(tick)
                            while len(self._round_tick_history) > 50:
                                oldest = next(iter(self._round_tick_history))
                                del self._round_tick_history[oldest]
                    except Exception as exc:
                        self.log_debug(f"RoundTickRecorder error: {exc}")
                    self._apply_ws_countdown(ws_cd)

                if is_new_issue:
                    self.notify(f"--- 🤖[GameBot] Ván mới: {self.issue_id} ---")
                    
            elif msg_type == "notify_count_down" or "count_down" in msg_type:
                with self._state_lock:
                    self.ws_connected = True
                    ws_cd = self._extract_ws_countdown(data)
                    if ws_cd is not None:
                        self.ws_state = "countdown"
                        self._apply_ws_countdown(ws_cd)

            elif msg_type == "notify_result" or "result" in msg_type:
                kr = data.get("killed_room") if data.get("killed_room") is not None else data.get("killed_room_id")
                if kr is None and isinstance(data.get("data"), dict):
                    kr = data["data"].get("killed_room") or data["data"].get("killed_room_id")
                
                if kr is not None:
                    try: krid = int(kr)
                    except Exception: krid = 0 
                    
                    if krid in ROOM_ORDER:
                        with self._state_lock:
                            self.killed_room = krid
                            self.last_killed_room = krid
                            self.ws_state = "settled"

                            for rid in ROOM_ORDER:
                                if rid == krid:
                                    self.room_stats[rid]["kills"] += 1
                                    self.room_stats[rid]["last_kill_round"] = self.round_index
                                else:
                                    self.room_stats[rid]["survives"] += 1
                            
                            try: self.total_rounds_played += 1
                            except Exception: pass

                            res_issue = new_issue if new_issue is not None else self.issue_id
                            killed_room_name = ROOM_NAMES.get(krid, "N/A")

                            prelock = self._prelock_snapshots.get(int(res_issue or 0))
                            if prelock:
                                self._house_bias_tracker.observe(prelock, krid)
                                try:
                                    with sqlite3.connect(DATABASE_PATH) as bias_conn:
                                        bias_conn.execute(
                                            """UPDATE ws_prelock_snapshots
                                               SET killed_room_id=? WHERE issue_id=?""",
                                            (krid, str(res_issue)),
                                        )
                                        for vector_key, values in self._house_bias_tracker.stats.items():
                                            bias_conn.execute(
                                                """INSERT OR REPLACE INTO house_bias_stats
                                                   (vector_key,hits,trials,sum_expected,sum_var,ts)
                                                   VALUES (?,?,?,?,?,?)""",
                                                (vector_key, values["hits"], values["trials"],
                                                 values["sum_expected"], values["sum_var"],
                                                 datetime.now(tz).isoformat()),
                                            )
                                except sqlite3.Error as exc:
                                    logger.error(f"Failed to persist Bayes result: {exc}")

                            if res_issue and res_issue not in self.scored_issue:
                                logger.info(f"Scoring result for issue {res_issue}. Killed: {killed_room_name}. Pending: {self.pending_choices}")
                                
                                for ai_key, choice in self.pending_choices.items():
                                    if ai_key == 'user_choice' or not choice or choice == "N/A":
                                        continue
                                    
                                    self.stats[ai_key]['games'] += 1
                                    is_win = (killed_room_name != choice)
                                    if is_win:
                                        self.stats[ai_key]['wins'] += 1
                                        self.stats[ai_key]['streak'] += 1
                                        self.stats[ai_key]['loss_streak'] = 0
                                    else:
                                        self.stats[ai_key]['streak'] = 0
                                        self.stats[ai_key]['loss_streak'] += 1
                                        self.stats[ai_key]['losses'] = self.stats[ai_key].get('losses', 0) + 1
                                    if ai_key in ("skip", "arbiter"):
                                        self.stats[ai_key]["plays"] += 1
                                        completed = self.stats[ai_key]["wins"] + self.stats[ai_key]["losses"]
                                        self.stats[ai_key]["win_rate"] = (
                                            self.stats[ai_key]["wins"] / completed if completed else 0.0
                                        )
                                    
                                    logger.info(f"AI {ai_key} predicted {choice}, actual {killed_room_name}, result {'Win' if is_win else 'Loss'}")

                                report = self._live_preview_report or {}
                                panel = report.get("ai_panel", {})
                                best_room = (
                                    report.get("override_room_id")
                                    or panel.get("skip", {}).get("tracking_best_room_id")
                                )
                                for ai_key in ("house", "gambler"):
                                    avoided = panel.get(ai_key, {}).get("avoid_rooms", [])
                                    stat = self.stats[ai_key]
                                    correct_avoid = int(krid in avoided)
                                    stat["avoid_accuracy"] = (
                                        stat["avoid_accuracy"] * max(0, stat["games"] - 1)
                                        + correct_avoid
                                    ) / max(1, stat["games"])
                                    if correct_avoid:
                                        stat["saved_losses"] += 1
                                    elif self.pending_choices.get(ai_key) == killed_room_name:
                                        stat["missed_wins"] += 1
                                if report.get("decision") != "PLAY":
                                    for ai_key in ("skip", "arbiter"):
                                        self.stats[ai_key]["skips"] += 1
                                        if best_room == krid:
                                            self.stats[ai_key]["saved_losses"] += 1
                                        else:
                                            self.stats[ai_key]["missed_wins"] += 1
                                
                                self.scored_issue.add(res_issue)
                            
                            # Xử lý kết quả cược VÀ lấy record
                            bet_record = self._mark_bet_result_from_issue(res_issue, krid)
                            if (
                                self.cooldown_rounds_remaining > 0
                                and (not bet_record or bet_record.get("result") != "Thua")
                            ):
                                self.cooldown_rounds_remaining = max(
                                    0, self.cooldown_rounds_remaining - 1
                                )
                        
                        # --- GỬI THÔNG BÁO KẾT QUẢ ---
                        decision_report = self._live_preview_report or {}
                        if decision_report and str(decision_report.get("issue_id")) == str(res_issue):
                            was_play = decision_report.get("decision") == "PLAY"
                            tracked_room = (
                                decision_report.get("override_room_id")
                                or decision_report.get("ai_panel", {}).get("skip", {}).get(
                                    "tracking_best_room_id"
                                )
                            )
                            outcome = (
                                "win" if was_play and tracked_room != krid
                                else "loss" if was_play
                                else "saved_loss" if tracked_room == krid
                                else "missed_win"
                            )
                            self._save_round_decision(decision_report, krid, outcome)
                        self.fetch_balances_3games() # Cập nhật số dư/lãi/lỗ
                        if bet_record:
                            bet_record["balance_after"] = (
                                float(self.current_balance)
                                if self.current_balance is not None else None
                            )
                            if bet_record.get("result") == "Thắng":
                                before = bet_record.get("balance_before")
                                after = bet_record.get("balance_after")
                                bet_record["balance_diff_delta"] = (
                                    float(after) - float(before)
                                    if before is not None and after is not None
                                    else "pending_balance_diff"
                                )
                                bet_record["delta"] = bet_record["balance_diff_delta"]
                                bet_record["theoretical_pool_delta"] = None
                        
                        result_message = (
                            f"--- 🤖[GameBot] Kết quả ván {res_issue} ---\n"
                            f"☠️ Sát thủ: {killed_room_name}\n"
                        )
                        if bet_record and bet_record.get('placed'):
                            result_message += f"🎯 Kết quả cược: {bet_record.get('result', 'N/A')}\n"
                        else:
                            result_message += "🎯 Kết quả cược: (Không cược)\n"
                        
                        bal_str = f"{self.current_balance:.4f}" if self.current_balance is not None else "N/A"
                        result_message += f"💰 Lãi/Lỗ hiện tại: {self.total_profit:+.4f}\n"
                        result_message += f"💵 Số dư mới: {bal_str}"
                        
                        self.notify(result_message)
        except Exception as e:
            self.log_debug(f"on_ws_message err: {e}")

    def on_ws_close(self, ws, code, reason):
        self.log_debug(f"WS closed: {code} {reason}")
        with self._state_lock:
            self._ws["ws"] = None
            self.ws_connected = False
            self.ws_state = "disconnected"

    def on_ws_error(self, ws, err):
        self.log_debug(f"WS error: {err}")

    def _on_ws_ping(self, wsapp, message):
        self.log_debug("Received ping")

    def _on_ws_pong(self, wsapp, message):
        self.log_debug("Received pong")

    def start_ws(self):
        backoff = 0.8
        while not self.stop_flag:
            try:
                ws_app = websocket.WebSocketApp(
                    WS_URL,
                    on_open=self.on_ws_open,
                    on_message=self.on_ws_message,
                    on_close=self.on_ws_close,
                    on_error=self.on_ws_error,
                    on_ping=self._on_ws_ping,
                    on_pong=self._on_ws_pong,
                )
                self._ws["ws"] = ws_app 

                def heartbeat():
                    while True:
                        if self.stop_flag: break
                        ws_inner = self._ws.get("ws")
                        try:
                            if ws_inner and hasattr(ws_inner, "send"):
                                try:
                                    self._hb_sent_ts = time.time()
                                    ws_inner.send(json.dumps({"msg_type": "heartbeat"}))
                                except Exception as e:
                                    self.log_debug(f"HB send error: {e}")
                                    break 
                        except Exception as e:
                            self.log_debug(f"HB check error: {e}")
                        
                        for _ in range(5):
                            if self.stop_flag: break
                            time.sleep(1)

                hb_thread = threading.Thread(target=heartbeat, daemon=True)
                hb_thread.start()

                ws_app.run_forever(ping_interval=10, ping_timeout=5, sslopt={"cert_reqs": ssl.CERT_NONE})
            
            except Exception as e:
                self.log_debug(f"start_ws exception: {e}")

            self._ws["ws"] = None 
            if self.stop_flag: break
            
            t = min(backoff + random.random() * 0.6, 30)
            self.log_debug(f"Reconnect WS after {t}s")
            time.sleep(t)
            backoff = min(backoff * 1.6, 30)

    def monitor_loop(self):
        while not self.stop_flag:
            now = time.time()
            
            # Tự động cập nhật số dư
            if (now - (self.last_balance_ts or 0)) > self.BALANCE_POLL_INTERVAL:
                self.fetch_balances_3games()
            if self._enforce_stop_loss():
                break
            
            with self._state_lock:
                last_msg_age = max(0.0, now - self.last_msg_ts)
                stat_age = (
                    max(0.0, now - self.ws_last_stat_ts)
                    if self.ws_last_stat_ts is not None else None
                )
                wsobj = self._ws.get("ws")
                refresh_subscription = (
                    last_msg_age > 15
                    or (
                        stat_age is not None
                        and stat_age > WS_STATS_STALE_AFTER_S
                    )
                )
                if (
                    refresh_subscription
                    and wsobj
                    and hasattr(wsobj, "send")
                    and (
                        self._last_ws_stats_resubscribe_ts is None
                        or now - self._last_ws_stats_resubscribe_ts
                        >= WS_STATS_RESUBSCRIBE_INTERVAL_S
                    )
                ):
                    self._last_ws_stats_resubscribe_ts = now
                    request_stats = True
                else:
                    request_stats = False

            if request_stats:
                try:
                    payload = {"msg_type": "handle_enter_game", "asset_type": self.selected_currency_unit, "user_id": self.USER_ID, "user_secret_key": self.SECRET_KEY}
                    wsobj.send(json.dumps(payload))
                    logger.warning("WS room stats are stale; requested a fresh game subscription.")
                except Exception as e:
                    logger.warning(f"Unable to refresh stale WS room stats: {e}")

            if last_msg_age > 30:
                self.log_debug("No ws msg >30s, force reconnect")
                try:
                    if wsobj:
                        wsobj.close() 
                except Exception as e:
                    self.log_debug(f"monitor close err: {e}")
            
            time.sleep(2.0)

    def init_database(self):
        try:
            conn = sqlite3.connect(DATABASE_PATH)
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS game_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id TEXT,
                    killed_room_id INTEGER,
                    room_rates TEXT,
                    trends TEXT,
                    timestamp DATETIME,
                    asset_type TEXT
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id TEXT,
                    predicted_room TEXT,
                    actual_room TEXT,
                    ai_type TEXT,
                    confidence REAL,
                    result TEXT,
                    timestamp DATETIME
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS ws_prelock_snapshots (
                    issue_id TEXT PRIMARY KEY,
                    asset_type TEXT,
                    room_metrics_json TEXT,
                    killed_room_id INTEGER,
                    user_bet_room_id INTEGER,
                    user_bet_amount REAL,
                    flags_json TEXT,
                    ts DATETIME
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS house_bias_stats (
                    vector_key TEXT PRIMARY KEY,
                    hits INTEGER DEFAULT 0,
                    trials INTEGER DEFAULT 0,
                    sum_expected REAL DEFAULT 0,
                    sum_var REAL DEFAULT 0,
                    ts DATETIME
                )
            ''')
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS round_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id TEXT,
                    opening_json TEXT,
                    ai_panel_json TEXT,
                    entry_readiness REAL,
                    slippage_stage TEXT,
                    killed_room_id INTEGER,
                    outcome TEXT,
                    timestamp DATETIME
                )
            ''')
            cursor.execute(
                "SELECT vector_key,hits,trials,sum_expected,sum_var FROM house_bias_stats"
            )
            persisted = cursor.fetchall()
            with self._state_lock:
                for key, hits, trials, sum_expected, sum_var in persisted:
                    if key in self._house_bias_tracker.stats:
                        self._house_bias_tracker.stats[key] = {
                            "hits": int(hits), "trials": int(trials),
                            "sum_expected": float(sum_expected),
                            "sum_var": float(sum_var),
                        }
            if not persisted:
                cursor.execute(
                    """SELECT room_metrics_json,killed_room_id
                       FROM ws_prelock_snapshots
                       WHERE killed_room_id IS NOT NULL
                       ORDER BY ts DESC LIMIT 300"""
                )
                replay = cursor.fetchall()
                for raw_metrics, killed_id in reversed(replay):
                    try:
                        self._house_bias_tracker.observe(
                            {"room_metrics": json.loads(raw_metrics)}, int(killed_id)
                        )
                    except (TypeError, ValueError, json.JSONDecodeError):
                        logger.warning("Skipping invalid persisted prelock snapshot during Bayes replay.")
                for key, values in self._house_bias_tracker.stats.items():
                    cursor.execute(
                        """INSERT OR REPLACE INTO house_bias_stats
                           (vector_key,hits,trials,sum_expected,sum_var,ts)
                           VALUES (?,?,?,?,?,?)""",
                        (key, values["hits"], values["trials"], values["sum_expected"],
                         values["sum_var"], datetime.now(tz).isoformat()),
                    )
            conn.commit()
            conn.close()
            logger.info("Database initialized successfully.")
        except Exception as e:
            logger.error(f"Database init error: {e}")

    def stop(self):
        """Request the GameBot thread to stop."""
        self.stop_flag = True
        try:
            wsobj = self._ws.get("ws")
            if wsobj:
                wsobj.close()
        except Exception:
            pass

    def run(self):
        """Đây là hàm main() của bumx.py, giờ nó là hàm run() của thread"""
        try:
            self.init_database()
            self.notify("🤖[GameBot] Đang khởi động... Lấy số dư ban đầu.")
            
            self.fetch_balances_3games()
            if self.current_balance is None:
                detail = f" ({self._last_wallet_error})" if self._last_wallet_error else ""
                raise RuntimeError(
                    f"Unable to retrieve the {self.selected_currency_unit} balance; refusing to start betting.{detail}"
                )
            self.notify(f"🤖[GameBot] Số dư ban đầu: {self.current_balance:.4f} {self.selected_currency_unit}")
            if self._enforce_stop_loss():
                return

            # Khởi động WS và Monitor trong các thread con
            threading.Thread(target=self.start_ws, daemon=True).start()
            threading.Thread(target=self.monitor_loop, daemon=True).start()
            threading.Thread(target=self.analysis_loop, daemon=True).start()
            
            self.notify("🤖[GameBot] ĐÃ KHỞI ĐỘNG. Chờ ván mới...")

            # Vòng lặp chính của AI (thay thế cho vòng lặp UI `rich`)
            while not self.stop_flag:
                now = time.time()
                if self.issue_id:
                    self._run_arbiter_tick()
                    time.sleep(0.5)
                    continue
                time.sleep(0.5)
                continue

                elapsed = now - (self.issue_start_ts or 0)

                # Use cached AI choices so slow HTTP analysis cannot block WS auditing.
                if self._last_analysis_tuple is None:
                    sorted_rates = []
                    trends = {}
                    ai1_choice = ai2_choice = ai3_choice = advanced_choice = "N/A"
                    advanced_confidence = 0.0
                    patterns = {}
                else:
                    (
                        new_issue_id, sorted_rates, killed_room_name, trends,
                        ai1_choice, ai2_choice, ai3_choice, advanced_choice,
                        advanced_confidence, patterns
                    ) = self._last_analysis_tuple
                
                if self.issue_id and not self.prediction_locked:
                    with self._state_lock:
                        self.pending_choices['ai1'] = ai1_choice
                        self.pending_choices['ai2'] = ai2_choice
                        self.pending_choices['ai3'] = ai3_choice
                        self.pending_choices['adv'] = advanced_choice

                audit_report = None
                switch_state = {"status": "idle"}
                switched_path = False
                ai_skip_auto_active = False
                try:
                    _, live_cd, _, _ = self.get_synced_countdown()
                except (TypeError, ValueError):
                    live_cd = None
                if self.issue_id:
                    ws_tick_count = self.ws_tick_count
                    audit_report = self.audit_round(
                        {
                            "ai1": ai1_choice, "ai2": ai2_choice,
                            "ai3": ai3_choice, "adv": advanced_choice,
                        },
                        sorted_rates,
                        patterns,
                        elapsed,
                        trends=trends,
                        adv_confidence=advanced_confidence,
                    )
                    ai_skip_auto_active = bool(
                        self.ai_skip_auto_mode
                        and (
                            audit_report["decision"] == "SKIP"
                            or self.issue_id in self._ai_skip_scan_states
                        )
                    )
                    if ai_skip_auto_active:
                        recommendation = self._update_ai_skip_scan(
                            audit_report, ws_tick_count, live_cd
                        )
                    else:
                        recommendation = self.psychology_ai.recommend_room_switch(audit_report)
                    if recommendation and not self.prediction_locked:
                        self.request_room_switch(self.issue_id, recommendation)
                    switch_state = self.get_room_switch_state(self.issue_id)

                    if switch_state["status"] == "switched":
                        findings = audit_report["psychology_findings"]
                        switched_room_id = int(switch_state["room_id"])
                        switched_risk = findings["room_risk_scores"].get(str(switched_room_id))
                        ws_age = findings.get("ws_data_age_s")
                        switch_mode = (
                            switch_state.get("recommendation", {}).get("mode")
                        )
                        force_skip_path = bool(
                            self.ai_skip_auto_mode and switch_mode == "AI_SKIP_AUTO"
                        )
                        scan_action_allows_bet = audit_report.get("scan_action") in {
                            "LOCK_GOOD_ROOM",
                            "COMMIT_BEST_AT_CUTOFF",
                        }
                        switched_path = bool(
                            audit_report["room_switch_data_valid"]
                            and (
                                "scan_action" not in audit_report
                                or (
                                    scan_action_allows_bet
                                    and not audit_report.get("ai_skip_auto_hard_blockers")
                                )
                            )
                            and switched_risk is not None
                            and float(switched_risk) <= self.psychology_ai.SAFE_ROOM_RISK_LIMIT
                            and self.ws_connected
                            and ws_age is not None
                            and float(ws_age) <= WS_STATS_STALE_AFTER_S
                            and live_cd is not None
                            and live_cd > 10
                        )
                        if switched_path:
                            audit_report["decision_before_room_switch"] = audit_report["decision"]
                            audit_report["decision"] = "PLAY"
                            audit_report["override_room_id"] = switched_room_id
                            if force_skip_path:
                                audit_report["stake_multiplier"] = min(
                                    0.50,
                                    max(
                                        0.0,
                                        float(
                                            switch_state.get("recommendation", {}).get(
                                                "stake_multiplier",
                                                audit_report.get("stake_multiplier", 0.0),
                                            )
                                        ),
                                    ),
                                )
                                audit_report["scan_action"] = switch_state.get(
                                    "recommendation", {}
                                ).get("scan_action", audit_report.get("scan_action"))
                                audit_report["recommended_ai_to_follow"] = "Psychology AI (AI_SKIP_AUTO)"
                                audit_report["behavioral_thesis"] = (
                                    f"AI_SKIP_AUTO đã đổi phòng sang {ROOM_NAMES[switched_room_id]} "
                                    f"theo {audit_report.get('scan_action')}; "
                                    f"WS risk {float(switched_risk):.1f}/95, "
                                    f"mức cược {audit_report['stake_multiplier']:.2f}x."
                                )
                            else:
                                audit_report["recommended_ai_to_follow"] = "Psychology AI"
                                audit_report["stake_multiplier"] = min(
                                    0.5, max(0.0, float(self.max_bet_multiplier))
                                )
                                audit_report["behavioral_thesis"] = (
                                    f"Psychology AI đã đổi sang {ROOM_NAMES[switched_room_id]} "
                                    f"(chỉ số phòng {float(switched_risk):.1f}/95); "
                                    "WS vẫn mới và countdown còn mở, tiếp tục cược tối đa 0.5x."
                                )
                        else:
                            audit_report["decision"] = "SKIP"
                            audit_report["override_room_id"] = None
                            audit_report["stake_multiplier"] = 0.0
                            audit_report["red_flags"].append("SWITCHED_ROOM_NO_LONGER_SAFE")
                    elif switch_state["status"] in ("pending", "failed"):
                        audit_report["decision"] = "SKIP"
                        audit_report["override_room_id"] = None
                        audit_report["stake_multiplier"] = 0.0
                        audit_report["red_flags"].append(
                            "ROOM_SWITCH_PENDING"
                            if switch_state["status"] == "pending"
                            else "ROOM_SWITCH_FAILED"
                        )

                    audit_report["room_switch"] = {
                        "status": switch_state["status"],
                        "from_room_id": (
                            switch_state.get("recommendation", {}).get("from_room_id")
                            if switch_state.get("recommendation") else None
                        ),
                        "to_room_id": switch_state.get("room_id"),
                        "from_risk_score": (
                            switch_state.get("recommendation", {}).get("from_risk_score")
                            if switch_state.get("recommendation") else None
                        ),
                        "to_risk_score": (
                            switch_state.get("recommendation", {}).get("to_risk_score")
                            if switch_state.get("recommendation") else None
                        ),
                        "mode": (
                            switch_state.get("recommendation", {}).get("mode")
                            if switch_state.get("recommendation") else None
                        ),
                        "ai_skip_auto_mode": self.ai_skip_auto_mode,
                    }
                    betting_window_open = live_cd is not None and live_cd > 10
                    audit_report["betting_status"] = (
                        "OPEN"
                        if betting_window_open and not self.prediction_locked
                        else "LOCKED"
                    )
                    if audit_report["betting_status"] == "LOCKED":
                        audit_report["red_flags"] = list(dict.fromkeys(
                            [*audit_report.get("red_flags", []), "BETTING_LOCKED"]
                        ))
                    self._live_preview_report = audit_report
                    audit_sig = (
                        self.issue_id,
                        audit_report["decision"],
                        audit_report["risk_level"],
                        audit_report.get("override_room_id"),
                        audit_report.get("scan_count"),
                        audit_report.get("scan_action"),
                        switch_state["status"],
                        tuple(audit_report.get("red_flags", ())),
                    )
                    if audit_sig != self._last_logged_live_audit_sig:
                        self._last_logged_live_audit_sig = audit_sig
                        self.notify(
                            json.dumps(audit_report, ensure_ascii=False, separators=(",", ":"))
                        )

                if switch_state["status"] == "switched":
                    target_room_id = int(switch_state["room_id"]) if switched_path else None
                elif switch_state["status"] in ("pending", "failed"):
                    target_room_id = None
                else:
                    target_room_id = (
                        audit_report.get("override_room_id")
                        if audit_report and audit_report.get("decision") == "PLAY"
                        else None
                    )
                target_choice_name = ROOM_NAMES.get(target_room_id) if target_room_id else None

                self.predicted_room = target_room_id

                # 2. Kiểm tra thời gian cược
                bet_window_open = live_cd is not None and live_cd > 10
                
                if (self.use_autobet and bet_window_open and not self.prediction_locked
                    and not self.auto_bet_paused and self.issue_id 
                    and getattr(self, "cooldown_rounds_remaining", 0) <= 0
                    and audit_report and audit_report.get("decision") == "PLAY"
                    and self.issue_id not in self.bet_sent_for_issue
                    and self.issue_id not in self.bet_pending_for_issue):
                    
                    if self._enforce_stop_loss():
                        continue
                        
                    elif self.capital_preservation_threshold < 0 and self.total_profit <= self.capital_preservation_threshold:
                        self.auto_bet_paused = True
                        self.notify(f"🤖[GameBot] ⚠️ TỔNG LỖ ĐÃ VƯỢT NGƯỠNG BẢO TOÀN VỐN ({self.capital_preservation_threshold}). TẠM DỪNG AUTO-BET.", logging.WARNING)
                    
                    else:
                        if target_choice_name and target_choice_name != "N/A":
                            safe_multiplier = min(
                                max(0.0, float(audit_report.get("stake_multiplier", 0.0))),
                                min(float(self.max_bet_multiplier), 1.0),
                                1.0,
                            )
                            adjusted_bet = self.base_bet * safe_multiplier

                            if target_room_id and adjusted_bet > 0:
                                verified, verify_reason = self._verify_switched_room_before_bet(
                                    target_room_id, audit_report
                                )
                                if not verified:
                                    audit_report["red_flags"] = list(dict.fromkeys(
                                        [*audit_report.get("red_flags", []), verify_reason]
                                    ))
                                    audit_report["decision"] = "SKIP"
                                    audit_report["stake_multiplier"] = 0.0
                                    self.notify(
                                        f"🤖[GameBot] Hủy cược phút chót: {verify_reason}",
                                        logging.WARNING,
                                    )
                                    self.prediction_locked = True
                                    continue
                                self.prediction_locked = True
                                self.predicted_room = target_room_id
                                
                                self.place_bet_async(
                                    self.issue_id, 
                                    target_room_id, 
                                    float(round(adjusted_bet, 4)), 
                                    algo_used=(
                                        f"{'PSYCHOLOGY_AI_SWITCH' if switched_path else 'RISK_AUDIT_AI'}_"
                                        f"{audit_report['recommended_ai_to_follow']} "
                                        f"(WS risk index: {audit_report['behavioral_risk_score']:.1f}/95, mult: {safe_multiplier:.2f})"
                                    )
                                )
                                
                                self.pending_choices['user_choice'] = target_choice_name
                        else:
                            logger.warning(f"[GameBot] AI không đưa ra lựa chọn, bỏ qua cược ván {self.issue_id}.")
                            self.prediction_locked = True
                
                # Giảm tải CPU, không cần lặp nhanh như UI
                time.sleep(0.5) 
                
        except Exception as e:
            logger.error(f"Lỗi nghiêm trọng trong GameBot run(): {e}", exc_info=True)
            self.notify(f"🤖[GameBot] ❌ Lỗi nghiêm trọng: {e}. Thread đã dừng.", logging.ERROR)
        finally:
            self.notify("🤖[GameBot] Đã dừng.")

    def _round_timing(self):
        now = time.time()
        elapsed = max(0.0, now - (self.issue_start_ts or now))
        _, live_cd, initial_cd, _ = self.get_synced_countdown()
        cd_elapsed = (
            max(0.0, float(initial_cd) - float(live_cd))
            if initial_cd is not None and live_cd is not None else 0.0
        )
        effective_elapsed = max(elapsed, cd_elapsed)
        initial = float(initial_cd) if initial_cd is not None else 60.0
        if initial >= self.observe_seconds + MIN_DECISION_WINDOW_S:
            observe_target = self.observe_seconds
            clamp_flag = False
        else:
            observe_target = max(0.0, initial - MIN_DECISION_WINDOW_S)
            clamp_flag = True
        if self.issue_joined_midround and live_cd is not None and live_cd <= OBSERVE_FIRST_SECONDS:
            phase = "OPENING_OBSERVE_30S"
        elif effective_elapsed < observe_target and (live_cd is None or live_cd > 10.0):
            phase = "OPENING_OBSERVE_30S"
        elif live_cd is not None and live_cd <= LOCK_BUFFER_COUNTDOWN_S:
            phase = "LOCKED_ANALYSIS_ONLY"
        elif live_cd is not None and live_cd <= self.skip_cutoff:
            phase = "FINAL_CUTOFF_WINDOW"
        else:
            phase = "DECISION_WINDOW"
        return phase, effective_elapsed, observe_target, live_cd, clamp_flag

    def _opening_flow(self, ticks):
        room_current = self.room_state
        pool_curve = [float(t.get("pool_growth_rate", 0.0)) for t in ticks]
        first = ticks[0] if ticks else {}
        first_rooms = first.get("rooms", {})
        early_leader = max(
            ROOM_ORDER,
            key=lambda rid: float(first_rooms.get(rid, {}).get("bet_share", 0.0)),
            default=None,
        )
        bait_reversals = sum(
            1 for rid in ROOM_ORDER
            if float(room_current[rid].get("bet_influx", 0.0)) < 0
            and float(first_rooms.get(rid, {}).get("bet_share", 0.0)) >= .15
        )
        early_whales = [
            rid for rid in ROOM_ORDER
            if float(first_rooms.get(rid, {}).get("whale_zscore_robust", 0.0)) >= 1.8
        ]
        return {
            "early_pool_velocity": pool_curve[0] if pool_curve else 0.0,
            "pool_growth_curve": pool_curve[-30:],
            "early_leader_room_id": early_leader,
            "bait_reversal_count": bait_reversals,
            "early_whale_rooms": early_whales,
            "late_ambush_risk": any(
                "LATE_SNIPE" in self._last_room_metrics.get("per_room", {}).get(rid, {}).get("tags", [])
                for rid in ROOM_ORDER
            ),
            "post_kill_reaction": any(
                "POST_KILL" in self._last_room_metrics.get("per_room", {}).get(rid, {}).get("tags", [])
                for rid in ROOM_ORDER
            ),
            "overdue_magnet_rooms": [
                rid for rid in ROOM_ORDER
                if "OVERDUE_MAGNET" in self._last_room_metrics.get("per_room", {}).get(rid, {}).get("tags", [])
            ],
            "house_intent_early_score": max(
                (self._last_room_metrics.get("per_room", {}).get(rid, {}).get("house_risk_score", 0.0)
                 for rid in ROOM_ORDER), default=0.0
            ),
            "gambler_fomo_early_score": max(
                (self._last_room_metrics.get("per_room", {}).get(rid, {}).get("psych_risk_score", 0.0)
                 for rid in ROOM_ORDER), default=0.0
            ),
        }

    def audit_round(self, choices, sorted_rates, patterns, elapsed, trends=None, adv_confidence=0.0):
        """Evaluate the four live psychology modules; historical rates are telemetry only."""
        with self._state_lock:
            self.max_bet_multiplier = min(1.0, max(0.0, float(self.max_bet_multiplier)))
            phase, effective_elapsed, observe_target, live_cd, clamped = self._round_timing()
            per_room = {}
            history = self._round_tick_history.get(int(self.issue_id or 0), deque())
            latest = history[-1].get("rooms", {}) if history else {}
            prev_metrics = self._last_room_metrics.get("per_room", {})
            total_players = max(0, int(self.ws_total_players))
            total_bet = max(0.0, float(self.ws_total_bet))
            for rid in ROOM_ORDER:
                rs = dict(self.room_state.get(rid, {}))
                tick_metric = dict(latest.get(rid, {}))
                players = int(rs.get("players", 0) or 0)
                bet = float(rs.get("bet", 0.0) or 0.0)
                player_share = players / max(1, total_players)
                bet_share = bet / max(1e-9, total_bet)
                previous = prev_metrics.get(rid, {})
                bet_share_jump = bet_share - float(previous.get("bet_share", bet_share))
                flow_metrics = {
                    **tick_metric,
                    "players": players, "bet": bet,
                    "avg_bet": float(rs.get("avg_bet", 0.0) or 0.0),
                    "player_share": player_share, "bet_share": bet_share,
                    "divergence": bet_share - player_share,
                    "player_influx": int(rs.get("player_influx", 0) or 0),
                    "bet_influx": float(rs.get("bet_influx", 0.0) or 0.0),
                    "bet_share_jump": bet_share_jump,
                    "late_money_ratio": max(0.0, float(rs.get("bet_influx", 0.0) or 0.0))
                                         / max(1.0, bet),
                    "rounds_since_kill": max(
                        0, self.round_index - int(self.room_stats[rid].get("last_kill_round") or 0)
                    ),
                    "whale_zscore_robust": float(tick_metric.get("whale_zscore_robust", 0.0) or 0.0),
                }
                per_room[rid] = {
                    **flow_metrics,
                    **self.crowd_intelligence.analyze_room(
                        rid, flow_metrics, history, self.base_bet,
                        min(.50, self.max_bet_multiplier)),
                }
            self._last_room_metrics = {
                **self._last_room_metrics,
                "per_room": per_room, "total_players": total_players,
                "total_bet": total_bet, "trends": trends or {},
                "rate_map": dict(sorted_rates or []),
            }
            self._last_whale_rooms = {r for r in ROOM_ORDER if "WHALE" in per_room[r]["tags"]}
            self._last_fomo_rooms = {r for r in ROOM_ORDER if "FOMO" in per_room[r]["tags"]}
            self._last_thin_rooms = {r for r in ROOM_ORDER if "EMPTY_OR_DUST_ROOM" in per_room[r]["tags"]}
            self._last_late_snipe_rooms = {
                r for r in ROOM_ORDER if {"BAIT_SWITCH", "LATE_SNIPE"}.intersection(per_room[r]["tags"])
            }
            history_ticks = list(history)

        opening = self._opening_flow(history_ticks)
        with self._state_lock:
            self.opening_flow_summary = opening
            bias_audit = self._house_bias_tracker.audit()
        house = self.house_ai.analyze(bias_audit)
        gambler = self.gambler_ai.analyze()
        skip = self.skip_ai.analyze(house, gambler, phase)
        arbiter = self.arbiter_ai.decide(
            phase, effective_elapsed, observe_target, house, gambler, skip, live_cd
        )
        red_flags = []
        if clamped:
            red_flags.append("SHORT_ROUND_OBSERVE_CLAMPED")
        if arbiter["gate"] == "JOINED_MIDROUND_OBSERVE_ONLY":
            red_flags.append("JOINED_MIDROUND_OBSERVE_ONLY")
        if arbiter["gate"] == "EXTEND_OBSERVE_LOW_SAMPLE":
            red_flags.append("EXTEND_OBSERVE_LOW_SAMPLE")
        if bias_audit["regime_hypothesis"] == "LIKELY_RANDOM_UNIFORM":
            red_flags.append("LIKELY_RANDOM_UNIFORM")
        panel = {"house": house, "gambler": gambler, "skip": skip, "arbiter": arbiter}
        rankings = skip.get("room_ranking", [])
        report = {
            "issue_id": self.issue_id,
            "decision": arbiter["decision"],
            "override_room_id": arbiter["override_room_id"],
            "stake_multiplier": arbiter["stake_multiplier"],
            "red_flags": red_flags,
            "behavioral_thesis": " | ".join(arbiter["decision_breakdown"]),
            "room_switch": {"status": "idle"},
            "betting_status": arbiter["gate"],
            "per_room_metrics": per_room,
            "room_safety_ranking": rankings,
            "market_regime": bias_audit["regime_hypothesis"],
            "house_bias_audit": bias_audit,
            "round_phase": phase,
            "opening_observe": {
                "observe_target_s": observe_target,
                "effective_elapsed_s": effective_elapsed,
                "remaining_observe_s": max(0.0, observe_target - effective_elapsed),
                "joined_midround": self.issue_joined_midround,
                "ticks_recorded_in_window": len(history_ticks),
                "opening_flow_summary": opening,
            },
            "ai_panel": panel,
            "self_gambler_state": gambler["self_gambler_state"],
            "entry_readiness_score": arbiter["entry_readiness_score"],
            "decision_breakdown": arbiter["decision_breakdown"],
            "scan_action": skip["scan_action"],
            "recommended_ai_to_follow": self.ai_to_follow,
            "risk_level": "LOW" if arbiter["entry_readiness_score"] >= 70 else "HIGH",
            "behavioral_risk_score": house["house_round_threat_score"],
            "psychology_findings": {
                "ws_data_age_s": (
                    max(0.0, time.time() - self.ws_last_stat_ts)
                    if self.ws_last_stat_ts is not None else None
                ),
                "room_risk_scores": {str(r): per_room[r]["composite_risk_score"] for r in ROOM_ORDER},
                "ws_behavior_flags": red_flags,
            },
            "room_switch_eligible": arbiter["decision"] == "PLAY",
            "room_switch_data_valid": True,
        }
        with self._state_lock:
            self._live_preview_report = report
            self.pending_choices.update({
                "house": ROOM_NAMES[house["preferred_safe_rooms"][0]]
                         if house["preferred_safe_rooms"] else None,
                "gambler": ROOM_NAMES[min(gambler["gambler_room_risk"],
                                          key=gambler["gambler_room_risk"].get)],
                "skip": ROOM_NAMES[skip["tracking_best_room_id"]]
                        if skip.get("tracking_best_room_id") else None,
                "arbiter": ROOM_NAMES[arbiter["override_room_id"]]
                           if arbiter["override_room_id"] else None,
            })
        return report

    def _run_arbiter_tick(self):
        if not self.issue_id:
            return
        elapsed = max(0.0, time.time() - (self.issue_start_ts or time.time()))
        report = self.audit_round({}, [], {}, elapsed)
        live_cd = self.get_synced_countdown()[1]
        issue = int(self.issue_id)
        target = report.get("override_room_id")
        self._live_preview_report = report

        if report["decision"] == "SESSION_STOP":
            self.auto_bet_paused = True
            self.stop_flag = True
            self.notify("Đạt giới hạn phiên; bot dừng để bảo vệ vốn.", logging.WARNING)
            return
        if report["round_phase"] in {"OPENING_OBSERVE_30S", "LOCKED_ANALYSIS_ONLY"}:
            return
        if report["decision"] != "PLAY" or target is None:
            return
        if live_cd is None or live_cd <= LOCK_BUFFER_COUNTDOWN_S:
            return
        if issue in self.bet_sent_for_issue or issue in self.bet_pending_for_issue:
            return

        switch_state = self.get_room_switch_state(issue)
        if switch_state["status"] == "idle":
            best = report["room_safety_ranking"][0]
            recommendation = {
                "from_room_id": int(target),
                "from_risk_score": float(best["effective_risk"]),
                "to_room_id": int(target),
                "to_risk_score": float(best["effective_risk"]),
                "mode": "ARBITER",
                "stake_multiplier": report["stake_multiplier"],
            }
            self.request_room_switch(issue, recommendation)
            return
        if switch_state["status"] != "switched":
            return
        target = int(switch_state["room_id"])
        report["room_switch"] = {"status": "switched", "to_room_id": target}
        verified, verify_reason = self._verify_switched_room_before_bet(target, report)
        if not verified:
            report["decision"] = "SKIP"
            report["override_room_id"] = None
            report["stake_multiplier"] = 0.0
            report["red_flags"] = list(dict.fromkeys(report["red_flags"] + [verify_reason]))
            self.notify(f"Hủy cược phút chót: {verify_reason}", logging.WARNING)
            return
        amount = round(self.base_bet * min(.50, report["stake_multiplier"],
                                            self.max_bet_multiplier), 4)
        if amount <= 0:
            return
        self.predicted_room = target
        self.prediction_locked = True
        self._save_round_decision(report)
        self.place_bet_async(issue, target, amount, algo_used="arbiter")

    def _save_round_decision(self, report, killed_room_id=None, outcome=None):
        try:
            with sqlite3.connect(DATABASE_PATH) as conn:
                issue = str(report.get("issue_id"))
                existing = conn.execute(
                    "SELECT id FROM round_decisions WHERE issue_id=? ORDER BY id DESC LIMIT 1",
                    (issue,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """INSERT INTO round_decisions
                           (issue_id,opening_json,ai_panel_json,entry_readiness,
                            slippage_stage,killed_room_id,outcome,timestamp)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (issue, json.dumps(report.get("opening_observe", {})),
                         json.dumps(report.get("ai_panel", {})),
                         report.get("entry_readiness_score", 0.0),
                         report.get("self_gambler_state", {}).get("slippage_stage", ""),
                         killed_room_id, outcome or "pending", datetime.now(tz).isoformat()),
                    )
                elif killed_room_id is not None:
                    conn.execute(
                        """UPDATE round_decisions SET killed_room_id=?,outcome=?
                           WHERE id=?""",
                        (killed_room_id, outcome or "settled", existing[0]),
                    )
        except sqlite3.Error as exc:
            logger.error(f"Unable to save round decision: {exc}")


# =================================================================


class GameBotDashboard:
    """Visual dark-mode dashboard synchronized in real time with GameBot WebSocket ticks."""

    PALETTE = {
        "bg": "#0f172a",
        "card": "#1e293b",
        "card_alt": "#162032",
        "border": "#334155",
        "text": "#f8fafc",
        "muted": "#94a3b8",
        "green": "#22c55e",
        "green_bg": "#14532d",
        "amber": "#f59e0b",
        "amber_bg": "#78350f",
        "red": "#ef4444",
        "red_bg": "#7f1d1d",
        "cyan": "#38bdf8",
        "cyan_bg": "#0c4a6e",
        "purple": "#a855f7",
        "killed_bg": "#450a0a",
    }

    def __init__(self, bot: GameBot):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.bot = bot
        self._enable_dpi_awareness()

        self.root = tk.Tk()
        self.root.title("Escape Master — Quantitative Risk & Crowd Psychology Auditor")
        self.root.geometry("1360x860")
        self.root.minsize(1120, 720)
        self.root.configure(bg=self.PALETTE["bg"])
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._last_log_snapshot: List[str] = []
        self._last_json_text: str = ""
        self._last_bet_sig: Tuple[Any, ...] = ()
        self._closing = False

        self._configure_styles()
        self._build_layout()

    @staticmethod
    def _enable_dpi_awareness():
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    def _configure_styles(self):
        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        p = self.PALETTE
        style.configure("TFrame", background=p["bg"])
        style.configure("Card.TFrame", background=p["card"])
        style.configure(
            "Quant.Treeview",
            background=p["card_alt"],
            foreground=p["text"],
            fieldbackground=p["card_alt"],
            borderwidth=0,
            rowheight=27,
            font=("Consolas", 10),
        )
        style.configure(
            "Quant.Treeview.Heading",
            background="#0b1220",
            foreground="#cbd5e1",
            borderwidth=0,
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Quant.Treeview", background=[("selected", "#334155")])
        style.configure("TNotebook", background=p["card"], borderwidth=0)
        style.configure("TNotebook.Tab", background="#0b1220", foreground=p["muted"], padding=(10, 5), font=("Segoe UI", 9, "bold"))
        style.map("TNotebook.Tab", background=[("selected", p["card"])], foreground=[("selected", p["text"])])

    def _make_card(self, parent, title: Optional[str] = None, padx=10, pady=8):
        tk = self.tk
        p = self.PALETTE
        frame = tk.Frame(parent, bg=p["card"], highlightbackground=p["border"], highlightthickness=1)
        if title:
            tk.Label(
                frame,
                text=title,
                bg=p["card"],
                fg=p["cyan"],
                font=("Segoe UI", 9, "bold"),
                anchor="w",
            ).pack(fill="x", padx=padx, pady=(pady, 4))
        body = tk.Frame(frame, bg=p["card"])
        body.pack(fill="both", expand=True, padx=padx, pady=(0, pady))
        return frame, body

    def _build_layout(self):
        tk = self.tk
        ttk = self.ttk
        p = self.PALETTE

        # 1. Header Bar: WS Sync & Countdown
        header = tk.Frame(self.root, bg="#0b1220", highlightbackground=p["border"], highlightthickness=1)
        header.pack(fill="x", padx=10, pady=(10, 6))

        left_hdr = tk.Frame(header, bg="#0b1220")
        left_hdr.pack(side="left", fill="x", expand=True, padx=12, pady=8)

        self.lbl_ws_badge = tk.Label(
            left_hdr, text="● WS CONNECTING", bg=p["amber_bg"], fg="#fde68a",
            font=("Segoe UI", 10, "bold"), padx=10, pady=4,
        )
        self.lbl_ws_badge.pack(side="left")

        self.lbl_ws_meta = tk.Label(
            left_hdr, text="State: -- | Ping: -- ms | Sync: -- | Tick #0",
            bg="#0b1220", fg=p["muted"], font=("Consolas", 10), padx=12,
        )
        self.lbl_ws_meta.pack(side="left")

        right_hdr = tk.Frame(header, bg="#0b1220")
        right_hdr.pack(side="right", padx=12, pady=6)

        self.lbl_issue = tk.Label(
            right_hdr, text="Ván #--", bg="#0b1220", fg=p["text"],
            font=("Segoe UI", 12, "bold"), padx=10,
        )
        self.lbl_issue.pack(side="left")

        self.lbl_countdown = tk.Label(
            right_hdr, text="⏱ --.-s", bg="#1e293b", fg=p["cyan"],
            font=("Consolas", 14, "bold"), padx=12, pady=4,
        )
        self.lbl_countdown.pack(side="left", padx=(4, 8))
        self.countdown_canvas = tk.Canvas(
            right_hdr, width=150, height=18, bg="#0b1220",
            highlightthickness=0,
        )
        self.countdown_canvas.pack(side="left", padx=(0, 8))
        self.countdown_canvas.create_rectangle(0, 4, 150, 14, fill="#1e293b", outline="")
        self.countdown_progress = self.countdown_canvas.create_rectangle(
            0, 4, 0, 14, fill=p["cyan"], outline=""
        )

        self.lbl_elapsed = tk.Label(
            right_hdr, text="WS LIVE | CHỜ DỮ LIỆU", bg="#0b1220", fg=p["muted"],
            font=("Consolas", 10, "bold"), padx=8,
        )
        self.lbl_elapsed.pack(side="left")
        self.observe_canvas = tk.Canvas(
            right_hdr, width=100, height=12, bg="#0b1220", highlightthickness=0
        )
        self.observe_canvas.pack(side="left", padx=4)
        self.observe_canvas.create_rectangle(0, 2, 100, 10, fill="#1e293b", outline="")
        self.observe_progress = self.observe_canvas.create_rectangle(
            0, 2, 0, 10, fill=p["cyan"], outline=""
        )

        # 2. Account KPI Strip + Controls
        kpi_bar = tk.Frame(self.root, bg=p["card"], highlightbackground=p["border"], highlightthickness=1)
        kpi_bar.pack(fill="x", padx=10, pady=(0, 6))

        self.kpi_vars: Dict[str, Any] = {}
        kpi_specs = [
            ("account", "Tài khoản / Tiền"),
            ("balance", "Số dư hiện tại"),
            ("starting", "Số dư gốc"),
            ("profit", "Lãi / Lỗ thực"),
            ("streak", "Chuỗi W / L"),
            ("ai_skip_win_rate", "Arbiter W/L | Saved"),
            ("mult", "Giới hạn Mult"),
        ]
        kpi_grid = tk.Frame(kpi_bar, bg=p["card"])
        kpi_grid.pack(side="left", fill="x", expand=True, padx=10, pady=6)

        self.kpi_labels: Dict[str, Any] = {}
        for idx, (key, title) in enumerate(kpi_specs):
            box = tk.Frame(kpi_grid, bg=p["card_alt"], highlightbackground=p["border"], highlightthickness=1)
            box.grid(row=0, column=idx, sticky="nsew", padx=4)
            kpi_grid.columnconfigure(idx, weight=1)
            tk.Label(box, text=title, bg=p["card_alt"], fg=p["muted"], font=("Segoe UI", 8)).pack(anchor="w", padx=8, pady=(4, 0))
            lbl = tk.Label(box, text="--", bg=p["card_alt"], fg=p["text"], font=("Consolas", 11, "bold"))
            lbl.pack(anchor="w", padx=8, pady=(0, 5))
            self.kpi_labels[key] = lbl

        btn_box = tk.Frame(kpi_bar, bg=p["card"])
        btn_box.pack(side="right", padx=10, pady=6)

        self.btn_pause = tk.Button(
            btn_box, text="⏸ Tạm dừng Auto-Bet", command=self.toggle_autobet,
            bg="#334155", fg=p["text"], activebackground="#475569", activeforeground=p["text"],
            relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2",
        )
        self.btn_pause.pack(side="left", padx=4)

        ai_skip_enabled = self.bot.ai_skip_auto_mode
        self.btn_ai_skip = tk.Button(
            btn_box, text=f"AI SKIP AUTO: {'ON' if ai_skip_enabled else 'OFF'}",
            command=self.toggle_ai_skip_auto,
            bg=p["green_bg"] if ai_skip_enabled else "#334155",
            fg="#bbf7d0" if ai_skip_enabled else p["muted"],
            activebackground="#166534" if ai_skip_enabled else "#475569",
            activeforeground="#ffffff", relief="flat",
            font=("Segoe UI", 9, "bold"), padx=8, pady=6, cursor="hand2",
        )
        self.btn_ai_skip.pack(side="left", padx=4)

        self.btn_refresh = tk.Button(
            btn_box, text="🔄 Cập nhật ví", command=self.refresh_wallet,
            bg="#0c4a6e", fg="#e0f2fe", activebackground="#0369a1", activeforeground="#ffffff",
            relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2",
        )
        self.btn_refresh.pack(side="left", padx=4)

        self.btn_copy = tk.Button(
            btn_box, text="📋 Copy JSON", command=self.copy_audit_json,
            bg="#1e293b", fg=p["cyan"], activebackground="#334155", activeforeground=p["cyan"],
            relief="flat", highlightbackground=p["border"], highlightthickness=1,
            font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2",
        )
        self.btn_copy.pack(side="left", padx=4)

        self.btn_stop = tk.Button(
            btn_box, text="⏹ Dừng Bot", command=self.on_close,
            bg=p["red_bg"], fg="#fecaca", activebackground="#991b1b", activeforeground="#ffffff",
            relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2",
        )
        self.btn_stop.pack(side="left", padx=(4, 0))

        # 3. Main Content Split (Left 60% / Right 40%)
        main_pane = tk.Frame(self.root, bg=p["bg"])
        main_pane.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        main_pane.columnconfigure(0, weight=6)
        main_pane.columnconfigure(1, weight=4)
        main_pane.rowconfigure(0, weight=1)

        left_col = tk.Frame(main_pane, bg=p["bg"])
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        right_col = tk.Frame(main_pane, bg=p["bg"])
        right_col.grid(row=0, column=1, sticky="nsew")

        # Left Top: 8-Room Matrix
        rooms_card, rooms_body = self._make_card(left_col, "TÂM LÝ ĐÁM ĐÔNG TRỰC TIẾP THEO WS (ĐIỂM AI CHỈ THAM KHẢO)")
        rooms_card.pack(fill="both", expand=True, pady=(0, 6))

        room_cols = (
            ("room", "Phòng", 140, "w"),
            ("players", "Người", 55, "e"),
            ("influx", "±Tick", 55, "e"),
            ("bet_influx", "±Tiền", 75, "e"),
            ("bet", "Cược", 75, "e"),
            ("avg_bet", "TB/Ng", 75, "e"),
            ("p_share", "%Ng", 58, "e"),
            ("b_share", "%Tiền", 60, "e"),
            ("div", "Lệch pha", 70, "e"),
            ("zscore", "Whale Z", 65, "e"),
            ("rate", "AI*", 48, "e"),
            ("risk", "WS Risk", 68, "e"),
            ("house", "House", 55, "e"),
            ("selfpct", "Self%", 55, "e"),
            ("tag", "Nhãn", 115, "w"),
        )
        self.rooms_tree = ttk.Treeview(
            rooms_body,
            columns=[c[0] for c in room_cols],
            show="headings",
            style="Quant.Treeview",
            height=9,
        )
        for col_id, heading, width, anchor in room_cols:
            self.rooms_tree.heading(col_id, text=heading)
            self.rooms_tree.column(col_id, width=width, minwidth=45, anchor=anchor)

        self.rooms_tree.tag_configure("normal", background=p["card_alt"], foreground=p["text"])
        self.rooms_tree.tag_configure("target", background=p["green_bg"], foreground="#bbf7d0")
        self.rooms_tree.tag_configure("whale", background=p["amber_bg"], foreground="#fde68a")
        self.rooms_tree.tag_configure("fomo", background=p["cyan_bg"], foreground="#bae6fd")
        self.rooms_tree.tag_configure("killed", background=p["killed_bg"], foreground="#fecaca")

        for rid in ROOM_ORDER:
            self.rooms_tree.insert("", "end", iid=f"room_{rid}", values=(ROOM_NAMES[rid],) + ("--",) * 14, tags=("normal",))
        self.rooms_tree.pack(fill="both", expand=True)

        self.lbl_room_totals = tk.Label(
            rooms_body,             text="Tổng người: 0 | Tổng cược: 0.0000 | *Điểm AI chỉ tham khảo",
            bg=p["card"], fg=p["muted"], font=("Consolas", 9), anchor="w",
        )
        self.lbl_room_totals.pack(fill="x", pady=(6, 0))

        # Left Bottom: 5-Axis Crowd & Pattern Telemetry
        metrics_card, metrics_body = self._make_card(left_col, "CHỈ SỐ CẤU TRÚC & TÂM LÝ ĐÁM ĐÔNG")
        metrics_card.pack(fill="x")

        self.metric_labels: Dict[str, Any] = {}
        metric_specs = [
            ("crowd_state", "Trạng thái đám đông"),
            ("instability", "Biến động sát giờ"),
            ("hhi_entropy", "HHI / Entropy Bet"),
            ("patterns", "Clustering / Vol"),
            ("cycles", "Cycles / Alternating"),
            ("influx_ratio", "Influx Ratio / Mẫu"),
        ]
        m_grid = tk.Frame(metrics_body, bg=p["card"])
        m_grid.pack(fill="x")
        for idx, (mkey, mtitle) in enumerate(metric_specs):
            row_i, col_i = divmod(idx, 3)
            m_grid.columnconfigure(col_i, weight=1)
            cell = tk.Frame(m_grid, bg=p["card_alt"], highlightbackground=p["border"], highlightthickness=1)
            cell.grid(row=row_i, column=col_i, sticky="nsew", padx=3, pady=3)
            tk.Label(cell, text=mtitle, bg=p["card_alt"], fg=p["muted"], font=("Segoe UI", 8)).pack(anchor="w", padx=7, pady=(3, 0))
            val_lbl = tk.Label(cell, text="--", bg=p["card_alt"], fg=p["text"], font=("Consolas", 10, "bold"))
            val_lbl.pack(anchor="w", padx=7, pady=(0, 4))
            self.metric_labels[mkey] = val_lbl

        self.lbl_post_kill = tk.Label(
            metrics_body, text="Phản ứng ván trước: --",
            bg=p["card"], fg="#cbd5e1", font=("Segoe UI", 9), anchor="w", wraplength=740, justify="left",
        )
        self.lbl_post_kill.pack(fill="x", pady=(6, 0))

        # Right Top: Audit Decision Banner
        audit_card, audit_body = self._make_card(right_col, "RỦI RO TÂM LÝ WS & QUYẾT ĐỊNH")
        audit_card.pack(fill="x", pady=(0, 6))

        top_dec = tk.Frame(audit_body, bg=p["card"])
        top_dec.pack(fill="x", pady=(0, 6))

        self.lbl_decision = tk.Label(
            top_dec, text="CHỜ DỮ LIỆU", bg="#334155", fg=p["text"],
            font=("Segoe UI", 16, "bold"), padx=16, pady=6,
        )
        self.lbl_decision.pack(side="left")

        dec_info = tk.Frame(top_dec, bg=p["card"])
        dec_info.pack(side="left", fill="x", expand=True, padx=10)
        self.lbl_audit_stage = tk.Label(
            dec_info, text="CHẾ ĐỘ: XEM TRƯỚC", bg=p["card"], fg=p["amber"],
            font=("Segoe UI", 9, "bold"), anchor="w",
        )
        self.lbl_audit_stage.pack(fill="x")
        self.lbl_risk_summary = tk.Label(
            dec_info, text="Chỉ số tâm lý WS: --/95 | -- | Cược: 0.00x",
            bg=p["card"], fg=p["text"], font=("Consolas", 10, "bold"), anchor="w",
        )
        self.lbl_risk_summary.pack(fill="x")
        self.lbl_target_room = tk.Label(
            dec_info, text="Phòng chọn: -- | AI theo: --",
            bg=p["card"], fg=p["cyan"], font=("Segoe UI", 9, "bold"), anchor="w",
        )
        self.lbl_target_room.pack(fill="x")
        self.lbl_psych_ai = tk.Label(
            dec_info, text="Psychology AI: chờ dữ liệu WS",
            bg=p["card"], fg=p["muted"], font=("Segoe UI", 9, "bold"), anchor="w",
            justify="left", wraplength=470,
        )
        self.lbl_psych_ai.pack(fill="x")

        self.lbl_red_flags = tk.Label(
            audit_body, text="Red Flags: --", bg=p["card_alt"], fg="#fca5a5",
            font=("Consolas", 9), anchor="w", justify="left", wraplength=470, padx=8, pady=5,
        )
        self.lbl_red_flags.pack(fill="x", pady=(0, 5))

        self.lbl_thesis = tk.Label(
            audit_body, text="Luận điểm: Đang chờ dữ liệu phiên...", bg=p["card"], fg=p["text"],
            font=("Segoe UI", 9), anchor="w", justify="left", wraplength=470,
        )
        self.lbl_thesis.pack(fill="x", pady=(0, 3))

        self.lbl_audit_note = tk.Label(
            audit_body, text="", bg=p["card"], fg=p["muted"],
            font=("Segoe UI", 8, "italic"), anchor="w", justify="left", wraplength=470,
        )
        self.lbl_audit_note.pack(fill="x")

        # Right Middle: 4 AI Trust Table
        ai_card, ai_body = self._make_card(right_col, "HỘI ĐỒNG 4 AI TÂM LÝ & QUYẾT ĐỊNH")
        ai_card.pack(fill="x", pady=(0, 6))

        ai_cols = (
            ("branch", "Nhánh", 95, "w"),
            ("choice", "Chọn phòng", 120, "w"),
            ("stats", "W/G (%)", 90, "e"),
            ("streak", "W/L", 50, "e"),
            ("trust", "Trạng thái", 130, "w"),
        )
        self.ai_tree = ttk.Treeview(
            ai_body,
            columns=[c[0] for c in ai_cols],
            show="headings",
            style="Quant.Treeview",
            height=4,
        )
        for col_id, heading, width, anchor in ai_cols:
            self.ai_tree.heading(col_id, text=heading)
            self.ai_tree.column(col_id, width=width, minwidth=45, anchor=anchor)
        self.ai_tree.tag_configure("trusted", background=p["green_bg"], foreground="#bbf7d0")
        self.ai_tree.tag_configure("untrusted", background=p["card_alt"], foreground=p["muted"])
        for key in ("house", "gambler", "skip", "arbiter"):
            self.ai_tree.insert("", "end", iid=f"ai_{key}", values=(key, "--", "0/0", "0/0", "--"), tags=("untrusted",))
        self.ai_tree.pack(fill="x")

        # Right Bottom: Tabs (Logs / JSON / Bet History)
        nb_card, nb_body = self._make_card(right_col, "NHẬT KÝ, JSON AUDIT & LỊCH SỬ CƯỢC")
        nb_card.pack(fill="both", expand=True)

        notebook = ttk.Notebook(nb_body)
        notebook.pack(fill="both", expand=True)

        tab_logs = tk.Frame(notebook, bg=p["card_alt"])
        tab_json = tk.Frame(notebook, bg=p["card_alt"])
        tab_bets = tk.Frame(notebook, bg=p["card_alt"])
        notebook.add(tab_logs, text="Nhật ký")
        notebook.add(tab_json, text="JSON Audit")
        notebook.add(tab_bets, text="Lịch sử cược")

        self.txt_logs = tk.Text(
            tab_logs, bg="#0b1220", fg="#e2e8f0", font=("Consolas", 9),
            relief="flat", wrap="word", state="disabled", height=10,
        )
        self.txt_logs.pack(fill="both", expand=True, padx=4, pady=4)

        self.txt_json = tk.Text(
            tab_json, bg="#0b1220", fg="#7dd3fc", font=("Consolas", 9),
            relief="flat", wrap="word", state="disabled", height=10,
        )
        self.txt_json.pack(fill="both", expand=True, padx=4, pady=4)

        bet_cols = (
            ("issue", "Ván", 75, "e"),
            ("room", "Phòng", 125, "w"),
            ("amount", "Cược", 70, "e"),
            ("result", "KQ", 65, "w"),
            ("time", "Giờ", 70, "e"),
        )
        self.bet_tree = ttk.Treeview(
            tab_bets,
            columns=[c[0] for c in bet_cols],
            show="headings",
            style="Quant.Treeview",
            height=8,
        )
        for col_id, heading, width, anchor in bet_cols:
            self.bet_tree.heading(col_id, text=heading)
            self.bet_tree.column(col_id, width=width, minwidth=45, anchor=anchor)
        self.bet_tree.pack(fill="both", expand=True, padx=4, pady=4)

    def toggle_autobet(self):
        with self.bot._state_lock:
            self.bot.auto_bet_paused = not self.bot.auto_bet_paused
            paused = self.bot.auto_bet_paused
        self.bot.notify(f"🤖[GameBot] {'TẠM DỪNG' if paused else 'TIẾP TỤC'} auto-bet từ giao diện.")

    def toggle_ai_skip_auto(self):
        with self.bot._state_lock:
            self.bot.ai_skip_auto_mode = not self.bot.ai_skip_auto_mode
            enabled = self.bot.ai_skip_auto_mode
        self.btn_ai_skip.configure(
            text=f"AI SKIP AUTO: {'ON' if enabled else 'OFF'}",
            bg=self.PALETTE["green_bg"] if enabled else "#334155",
            fg="#bbf7d0" if enabled else self.PALETTE["muted"],
        )
        self.bot.notify(
            f"🤖[GameBot] AI_SKIP_AUTO {'BẬT' if enabled else 'TẮT'} từ giao diện."
        )

    def refresh_wallet(self):
        threading.Thread(target=self.bot.fetch_balances_3games, daemon=True).start()

    def copy_audit_json(self):
        snap = self.bot.get_ui_snapshot()
        audit = snap.get("audit")
        if not audit:
            return
        text = json.dumps(audit, ensure_ascii=False, indent=2)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.bot.notify("📋 Đã sao chép JSON Audit vào clipboard.")
        except Exception:
            pass

    def on_close(self):
        if self._closing:
            return
        self._closing = True
        self.bot.stop()
        try:
            self.root.destroy()
        except Exception:
            pass

    def _update_header_and_kpis(self, snap: Dict[str, Any]):
        p = self.PALETTE
        ws = snap["ws"]
        rnd = snap["round"]
        acc = snap["account"]

        if not snap["bot_alive"]:
            self.lbl_ws_badge.configure(text="● BOT STOPPED", bg=p["red_bg"], fg="#fecaca")
        elif not ws["connected"]:
            self.lbl_ws_badge.configure(text="● WS RECONNECTING", bg=p["amber_bg"], fg="#fde68a")
        elif ws["last_stat_age_s"] is None:
            self.lbl_ws_badge.configure(text="● WS WAITING DATA", bg=p["amber_bg"], fg="#fde68a")
        elif ws["last_stat_age_s"] > WS_STATS_STALE_AFTER_S:
            self.lbl_ws_badge.configure(text="● WS DATA STALE", bg=p["red_bg"], fg="#fecaca")
        else:
            self.lbl_ws_badge.configure(text="● WS CONNECTED", bg=p["green_bg"], fg="#bbf7d0")

        rtt_txt = f"{ws['rtt_ms']:.0f}ms" if ws["rtt_ms"] is not None else "--"
        sync_txt = f"{ws['last_stat_age_s']:.1f}s" if ws["last_stat_age_s"] is not None else "--"
        heartbeat_age = ws.get("last_heartbeat_age_s")
        hb_txt = f"{heartbeat_age:.1f}s" if heartbeat_age is not None else "--"
        self.lbl_ws_meta.configure(
            text=f"State: {ws['state']} | Ping: {rtt_txt} | Data: {sync_txt} | HB: {hb_txt} | Tick #{ws['tick_count']}"
        )

        issue_txt = f"Ván #{rnd['issue_id']}" if rnd["issue_id"] else "Ván #--"
        self.lbl_issue.configure(text=issue_txt)

        eff_cd = ws["effective_countdown"]
        if eff_cd is not None:
            cd_str = f"⏱ {eff_cd:.1f}s"
            if eff_cd <= 10:
                cd_bg, cd_fg = p["red_bg"], "#fecaca"
            elif eff_cd <= 16:
                cd_bg, cd_fg = p["amber_bg"], "#fde68a"
            else:
                cd_bg, cd_fg = "#1e293b", p["cyan"]
            self.lbl_countdown.configure(text=cd_str, bg=cd_bg, fg=cd_fg)
            initial_cd = ws.get("initial_countdown")
            ratio = (
                max(0.0, min(1.0, eff_cd / float(initial_cd)))
                if initial_cd and initial_cd > 0 else 0.0
            )
            self.countdown_canvas.coords(
                self.countdown_progress, 0, 4, 150 * ratio, 14
            )
            self.countdown_canvas.itemconfigure(self.countdown_progress, fill=cd_fg)
        else:
            self.lbl_countdown.configure(text="⏱ --.-s", bg="#1e293b", fg=p["muted"])
            self.countdown_canvas.coords(self.countdown_progress, 0, 4, 0, 14)

        elapsed = rnd["elapsed"]
        audit = snap.get("audit") or {}
        phase = audit.get("round_phase", rnd.get("round_phase", "LOCKED_ANALYSIS_ONLY"))
        opening = audit.get("opening_observe", {})
        observed = float(opening.get("effective_elapsed_s", elapsed) or 0.0)
        observe_target = float(opening.get("observe_target_s", self.bot.observe_seconds) or 0.0)
        phase_labels = {
            "OPENING_OBSERVE_30S": f"⏱ QUAN SÁT 30s ({observed:.1f}/{observe_target:.1f}s)",
            "DECISION_WINDOW": "CỬA SỔ CHỌN LỆNH",
            "FINAL_CUTOFF_WINDOW": "CHỐT CUỐI",
            "LOCKED_ANALYSIS_ONLY": "ĐÃ KHÓA",
        }
        status_txt = phase_labels.get(phase, "ĐANG CHỜ WS")
        status_fg = p["red"] if phase == "LOCKED_ANALYSIS_ONLY" else (
            p["amber"] if phase == "FINAL_CUTOFF_WINDOW" else p["cyan"]
        )
        progress = min(1.0, observed / observe_target) if observe_target > 0 else 1.0
        self.observe_canvas.coords(self.observe_progress, 0, 2, 100 * progress, 10)
        self.lbl_elapsed.configure(
            text=f"{status_txt} | Ván chạy {elapsed:.1f}s",
            fg=status_fg,
        )

        bal = acc["current_balance"]
        start_bal = acc["starting_balance"]
        profit = acc["total_profit"]
        self.kpi_labels["account"].configure(text=f"{acc['user_id']} | {acc['currency']}")
        self.kpi_labels["balance"].configure(text=f"{bal:.4f}" if bal is not None else "N/A")
        self.kpi_labels["starting"].configure(text=f"{start_bal:.4f}" if start_bal is not None else "N/A")
        profit_fg = p["green"] if profit > 0 else p["red"] if profit < 0 else p["text"]
        self.kpi_labels["profit"].configure(text=f"{profit:+.4f}", fg=profit_fg)
        self.kpi_labels["streak"].configure(text=f"W{acc['win_streak']} / L{acc['lose_streak']}")
        ai_skip_total = acc["arbiter_wins"] + acc["arbiter_losses"]
        ai_skip_rate_fg = p["green"] if ai_skip_total else p["muted"]
        self.kpi_labels["ai_skip_win_rate"].configure(
            text=f"W{acc['arbiter_wins']} / L{acc['arbiter_losses']} | Saved {acc['arbiter_saved']}",
            fg=ai_skip_rate_fg,
        )
        self.kpi_labels["mult"].configure(text=f"{min(acc['max_bet_multiplier'], 1.0):.2f}x (Cược {acc['base_bet']})")

        if acc["auto_bet_paused"]:
            self.btn_pause.configure(text="▶ Tiếp tục Auto-Bet", bg=p["amber_bg"], fg="#fde68a")
        else:
            self.btn_pause.configure(text="⏸ Tạm dừng Auto-Bet", bg="#334155", fg=p["text"])

    def _update_rooms_and_metrics(self, snap: Dict[str, Any]):
        p = self.PALETTE
        ws = snap["ws"]
        rnd = snap["round"]
        metrics = snap["metrics"]
        audit = snap.get("audit") or {}

        for rm in snap["rooms"]:
            rid = rm["room_id"]
            influx = rm["player_influx"]
            influx_str = f"{influx:+d}" if influx else "0"
            rate_str = f"{rm['final_rate']:.1f}" if rm["final_rate"] is not None else "--"

            tags_text = []
            row_tag = "normal"
            if rm["is_target"]:
                tags_text.append("TARGET")
                row_tag = "target"
            if rm["is_whale"]:
                tags_text.append("WHALE")
                if row_tag == "normal":
                    row_tag = "whale"
            if rm["is_fomo"]:
                tags_text.append("FOMO")
                if row_tag == "normal":
                    row_tag = "fomo"
            if rm["is_last_killed"]:
                tags_text.append("VỪA DIỆT")
                if row_tag == "normal":
                    row_tag = "killed"
            if rm["is_overdue"]:
                tags_text.append("OVERDUE*")
            actual_tags = set(rm.get("tags", []))
            for tag, label in (
                ("EMPTY_OR_DUST_ROOM", "EMPTY"),
                ("SELF_SOLO_TARGET", "SELF!"),
                ("SELF_WHALE_RISK", "TARGET"),
                ("BAIT_SWITCH", "BAIT"),
                ("LATE_SNIPE", "SNIPE"),
                ("POST_KILL", "POST_KILL"),
                ("REPEAT_ROOM", "REPEAT"),
            ):
                if tag in actual_tags:
                    tags_text.append(label)
            if rm.get("is_target") and "GOOD" not in tags_text:
                tags_text.append("GOOD")

            vals = (
                rm["name"],
                str(rm["players"]),
                influx_str,
                f"{rm.get('bet_influx', 0.0):+.4f}",
                f"{rm['bet']:.4f}",
                f"{rm['avg_bet']:.4f}",
                f"{rm['player_share'] * 100:.1f}%",
                f"{rm['bet_share'] * 100:.1f}%",
                f"{rm['divergence'] * 100:+.1f}%",
                f"{rm['whale_zscore']:+.2f}",
                rate_str,
                f"{rm['risk_score']:.1f}/95",
                f"{rm.get('house_risk_score', 0.0):.1f}",
                f"{rm.get('projected_room_share', 0.0) * 100:.1f}%",
                ", ".join(tags_text) or "-",
            )
            self.rooms_tree.item(f"room_{rid}", values=vals, tags=(row_tag,))

        lk = ROOM_NAMES.get(rnd["last_killed_room"], "--")
        self.lbl_room_totals.configure(
            text=f"Tổng người: {ws['total_players']} | Tổng cược: {ws['total_bet']:.4f} | Vừa diệt: {lk} | Điểm AI chỉ tham khảo; risk từ WS"
        )

        psych = audit.get("psychology_findings", {})
        crowd_state = audit.get("crowd_state", "--")
        instability = psych.get("late_tick_instability", "--")
        self.metric_labels["crowd_state"].configure(text=crowd_state)
        self.metric_labels["instability"].configure(
            text=instability,
            fg=p["red"] if instability == "HIGH" else p["amber"] if instability == "MEDIUM" else p["green"],
        )
        self.metric_labels["hhi_entropy"].configure(text=f"{metrics['hhi_bet']:.3f} / {metrics['entropy_bet']:.3f}")
        self.metric_labels["patterns"].configure(text=f"{metrics['clustering']:.3f} / {metrics['low_volatility']:.3f}")
        self.metric_labels["cycles"].configure(text=f"{metrics['cycle_score']:.2f} (L{metrics['cycle_length']}) / {metrics['alternating']:.2f}")
        self.metric_labels["influx_ratio"].configure(text=f"{metrics['influx_ratio'] * 100:.1f}% / {metrics['history_games']}v")
        self.lbl_post_kill.configure(text=f"Phản ứng ván trước: {psych.get('post_kill_reaction', '--')}")

    def _update_audit_and_ai(self, snap: Dict[str, Any]):
        p = self.PALETTE
        audit = snap.get("audit")
        if audit:
            decision = audit.get("decision", "SKIP")
            risk_level = audit.get("risk_level", "--")
            risk_score = audit.get("behavioral_risk_score", 0.0)
            mult = audit.get("stake_multiplier", 0.0)
            target_id = audit.get("override_room_id")
            target_name = (
                "Đang quét, chưa chốt"
                if decision == "WAIT_SCAN"
                else ROOM_NAMES.get(target_id, "Không chọn") if target_id
                else "SKIP (Không vào)"
            )
            follow_ai = audit.get("recommended_ai_to_follow", "SKIP")

            dec_bg = (
                p["green_bg"] if decision == "PLAY"
                else p["amber_bg"] if decision == "WAIT_SCAN"
                else p["red_bg"]
            )
            dec_fg = (
                "#bbf7d0" if decision == "PLAY"
                else "#fde68a" if decision == "WAIT_SCAN"
                else "#fecaca"
            )
            self.lbl_decision.configure(text=decision, bg=dec_bg, fg=dec_fg)

            if audit.get("betting_status") == "LOCKED":
                stage_txt = "PHÂN TÍCH LIVE | CỬA SỔ CƯỢC ĐÃ ĐÓNG"
                stage_fg = p["cyan"]
            else:
                stage_txt = (
                    "CHẾ ĐỘ: CHỐT AUDIT CHÍNH THỨC"
                    if snap["is_official"]
                    else "CHẾ ĐỘ: XEM TRƯỚC LIVE (CHƯA CHỐT)"
                )
                stage_fg = p["green"] if snap["is_official"] else p["amber"]
            self.lbl_audit_stage.configure(text=stage_txt, fg=stage_fg)

            self.lbl_risk_summary.configure(text=f"Chỉ số tâm lý WS: {risk_score:.1f}/95 | {risk_level} | Cược: {mult:.2f}x")
            self.lbl_target_room.configure(text=f"Phòng: {target_name} | Theo AI: {follow_ai}")

            psych = audit.get("psychology_findings", {})
            switch = audit.get("room_switch") or {}
            switch_room = ROOM_NAMES.get(switch.get("to_room_id"), "--")
            switch_status = switch.get("status", "idle")
            signal_labels = {
                "WS_CROWD_OR_BET_CONCENTRATION": "cược tập trung",
                "WS_FOMO_HERDING": "FOMO",
                "WS_LATE_FLOW_SHOCK": "dòng tiền đổi sát giờ",
                "WS_POST_KILL_CHASING": "bắt cầu sau phòng chết",
            }
            signals = ", ".join(
                signal_labels.get(flag, flag)
                for flag in psych.get("ws_behavior_flags", [])
            ) or "chưa thấy tín hiệu bất thường"
            if audit.get("scan_action") == "HARD_SKIP":
                blockers = ", ".join(audit.get("ai_skip_auto_hard_blockers") or ["điều kiện an toàn"])
                psych_text, psych_fg = f"AI_SKIP_AUTO: HARD_SKIP — {blockers}", p["red"]
            elif switch_status == "pending":
                mode_label = (
                    "AI_SKIP_AUTO (AI cũ SKIP)"
                    if switch.get("mode") == "AI_SKIP_AUTO"
                    else "Psychology AI"
                )
                psych_text, psych_fg = f"{mode_label}: {signals}; đang vào {switch_room}…", p["amber"]
            elif switch_status == "switched" and decision == "PLAY":
                from_room = ROOM_NAMES.get(switch.get("from_room_id"), "phòng tham chiếu")
                from_risk = switch.get("from_risk_score")
                to_risk = switch.get("to_risk_score")
                mode_label = (
                    "AI_SKIP_AUTO (AI cũ SKIP)"
                    if switch.get("mode") == "AI_SKIP_AUTO"
                    else "Psychology AI"
                )
                if from_risk is not None and to_risk is not None:
                    psych_text = (
                        f"{mode_label}: {signals}; {from_room} {float(from_risk):.1f} "
                        f"→ {switch_room} {float(to_risk):.1f}/95; cược tối đa 0.5x"
                    )
                else:
                    psych_text = f"{mode_label}: {signals}; đã vào {switch_room}, cược tối đa 0.5x"
                psych_fg = p["green"]
            elif switch_status == "switched":
                psych_text = f"Psychology AI: đã đổi sang {switch_room}; WS/countdown hiện không an toàn nên bỏ cược"
                psych_fg = p["red"]
            elif switch_status == "failed":
                mode_label = (
                    "AI_SKIP_AUTO"
                    if switch.get("mode") == "AI_SKIP_AUTO"
                    else "Psychology AI"
                )
                psych_text, psych_fg = f"{mode_label}: {signals}; đổi phòng lỗi, đã bỏ cược", p["red"]
            elif audit.get("scan_action") in {"SCAN_CONTINUE", "SCAN_ANALYSIS_ONLY"}:
                tracking_room = ROOM_NAMES.get(audit.get("tracking_best_room_id"), "--")
                if audit.get("scan_action") == "SCAN_ANALYSIS_ONLY":
                    psych_text = (
                        f"AI_SKIP_AUTO: cửa cược đã khóa; vẫn phân tích WS live "
                        f"#{audit.get('scan_count', 0)}, theo dõi {tracking_room}"
                    )
                    psych_fg = p["cyan"]
                else:
                    psych_text = (
                        f"AI_SKIP_AUTO: quét WS #{audit.get('scan_count', 0)}; "
                        f"đang theo dõi {tracking_room}, chờ tick kế tiếp "
                        f"(còn {audit.get('count_down_now', '--')}s)"
                    )
                    psych_fg = p["amber"]
            elif psych.get("ws_behavior_flags"):
                if not audit.get("room_switch_eligible"):
                    blockers = ", ".join(audit.get("room_switch_blockers") or ["điều kiện an toàn"])
                    psych_text, psych_fg = f"Psychology AI: {signals}; chưa đổi phòng vì {blockers}", p["red"]
                else:
                    psych_text, psych_fg = f"Psychology AI: {signals}; chưa có phòng an toàn hơn", p["amber"]
            else:
                psych_text, psych_fg = "Psychology AI: đang giám sát WS live", p["muted"]
            self.lbl_psych_ai.configure(text=psych_text, fg=psych_fg)

            flags = audit.get("red_flags") or []
            self.lbl_red_flags.configure(
                text=f"Red Flags: {', '.join(flags) if flags else 'Không có cảnh báo'}",
                fg="#fca5a5" if flags else p["green"],
            )
            self.lbl_thesis.configure(text=f"Luận điểm: {audit.get('behavioral_thesis', '--')}")
            panel = audit.get("ai_panel", {})
            self_state = audit.get("self_gambler_state", {})
            bias = audit.get("house_bias_audit", {})
            vectors = bias.get("vectors", {})
            def rate(vector):
                return float(vectors.get(vector, {}).get("posterior_rate", .125)) * 100.0
            note = (
                f"Thắng lớn/Tổng thua {self_state.get('largest_win', 0):.2f}/"
                f"{self_state.get('total_losses_amount', 0):.2f} | "
                f"Turnover {self_state.get('total_turnover', 0):.2f} | "
                f"DD {self_state.get('drawdown_pct', 0):.1f}% | "
                f"Phiên {self_state.get('session_elapsed_min', 0):.1f}m/"
                f"{self_state.get('rounds_played', 0)} ván | "
                f"{self_state.get('slippage_stage', '--')} | Cooldown "
                f"{self_state.get('cooldown_rounds_remaining', 0)}\n"
                f"Bayes TopBet/Crowd/Whale/Self {rate('top1_bet'):.1f}/"
                f"{rate('fomo'):.1f}/{rate('whale'):.1f}/{rate('self_room'):.1f}% "
                f"vs 12.5% | N={bias.get('sample_size', 0)} "
                f"| {bias.get('regime_hypothesis', '--')}"
            )
            self.lbl_audit_note.configure(text=note)

            pretty_json = json.dumps(audit, ensure_ascii=False, indent=2)
            if pretty_json != self._last_json_text:
                self._last_json_text = pretty_json
                self.txt_json.configure(state="normal")
                self.txt_json.delete("1.0", "end")
                self.txt_json.insert("1.0", pretty_json)
                self.txt_json.configure(state="disabled")
        else:
            self.lbl_decision.configure(text="CHỜ DỮ LIỆU", bg="#334155", fg=p["text"])
            self.lbl_audit_stage.configure(text="CHẾ ĐỘ: ĐANG ĐỢI PHÂN TÍCH", fg=p["muted"])

        for branch in snap["ai_branches"]:
            vals = (
                branch["label"],
                branch["choice"],
                f"{branch['wins']}/{branch['games']} ({branch['win_rate'] * 100:.1f}%)",
                f"{branch['streak']}/{branch['loss_streak']}",
                branch["status_text"],
            )
            tag = "trusted" if branch["trusted"] else "untrusted"
            self.ai_tree.item(f"ai_{branch['key']}", values=vals, tags=(tag,))

    def _update_logs_and_bets(self, snap: Dict[str, Any]):
        logs = snap["logs"]
        if logs != self._last_log_snapshot:
            self._last_log_snapshot = list(logs)
            self.txt_logs.configure(state="normal")
            self.txt_logs.delete("1.0", "end")
            self.txt_logs.insert("1.0", "\n".join(logs[-100:]))
            self.txt_logs.see("end")
            self.txt_logs.configure(state="disabled")

        bets = snap["bet_history"]
        bet_sig = tuple((b.get("issue"), b.get("room"), b.get("amount"), b.get("result"), b.get("time")) for b in bets)
        if bet_sig != self._last_bet_sig:
            self._last_bet_sig = bet_sig
            for item_id in self.bet_tree.get_children():
                self.bet_tree.delete(item_id)
            for b in reversed(bets):
                rm_name = ROOM_NAMES.get(b.get("room"), str(b.get("room")))
                self.bet_tree.insert(
                    "", "end",
                    values=(b.get("issue"), rm_name, f"{float(b.get('amount', 0)):.4f}", b.get("result", "--"), b.get("time", "--")),
                )

    def _refresh(self):
        if self._closing:
            return
        try:
            snap = self.bot.get_ui_snapshot()
            self._update_header_and_kpis(snap)
            self._update_rooms_and_metrics(snap)
            self._update_audit_and_ai(snap)
            self._update_logs_and_bets(snap)
        except Exception as e:
            logger.debug(f"Dashboard refresh error: {e}")
        self.root.after(150, self._refresh)

    def run(self):
        self.root.after(100, self._refresh)
        self.root.mainloop()


def resolve_runtime_config(argv: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    """Resolve account and bot configuration from CLI args, in-file defaults, or interactive prompts."""
    parser = argparse.ArgumentParser(description="Escape Master GameBot + Quantitative Risk Auditor")
    parser.add_argument("--user-id", dest="user_id", default=None, help="Escape Master user ID")
    parser.add_argument("--secret-key", dest="secret_key", default=None, help="Escape Master secret key")
    parser.add_argument("--bet-amount", dest="bet_amount", type=float, default=None, help="Base bet amount")
    parser.add_argument("--asset-type", dest="asset_type", default=None, help="Currency unit: BUILD, USDT, XWORLD")
    parser.add_argument("--ai-to-follow", dest="ai_to_follow", default=None,
                        help="AI branch: arbiter, house, gambler, or skip")
    parser.add_argument("--stop-loss", dest="stop_loss", type=float, default=None, help="Stop-loss balance threshold")
    parser.add_argument(
        "--capital-preservation",
        dest="capital_preservation",
        type=float,
        default=None,
        help="Negative total_profit threshold to pause auto-bet",
    )
    parser.add_argument("--skip-cutoff", dest="skip_cutoff", type=float,
                        default=None, help="AI_SKIP cutoff countdown (default 13.5s)")
    parser.add_argument("--skip-extreme", action="store_true",
                        help="Allow HARD_SKIP when best room remains extreme-risk")
    parser.add_argument("--observe-seconds", dest="observe_seconds", type=float, default=30.0,
                        help="Opening observation duration (minimum 30s)")
    parser.add_argument("--max-rounds", dest="max_rounds", type=int, default=0)
    parser.add_argument("--max-session-minutes", dest="max_session_minutes", type=float, default=0.0)
    parser.add_argument("--take-profit", dest="take_profit", type=float, default=0.0)
    parser.add_argument("--allow-cutoff-fallback", action="store_true")
    parser.add_argument("--max-mult", dest="max_bet_multiplier", type=float, default=0.50)
    parser.add_argument("--cli", action="store_true", help="Run in terminal-only mode without visual GUI")
    args = parser.parse_args(argv)

    asset_options = {"1": "BUILD", "2": "USDT", "3": "XWORLD"}
    ai_options = {"arbiter", "house", "gambler", "skip"}

    # 1. User ID: CLI -> cấu hình trong file -> biến môi trường -> nhập tay
    raw_uid = args.user_id if args.user_id is not None else USER_ID
    uid_text = str(raw_uid).strip() if raw_uid is not None else ""
    if not uid_text:
        uid_text = os.environ.get("ESCAPE_USER_ID", "").strip()
    if not uid_text:
        uid_text = input("Escape Master user ID [4456176]: ").strip() or "4456176"
    try:
        user_id = int(uid_text)
    except ValueError:
        print("User ID phải là số nguyên.")
        return None

    # 2. Bet amount: CLI -> cấu hình trong file -> nhập tay
    if args.bet_amount is not None:
        bet_amount = float(args.bet_amount)
    elif BET_AMOUNT is not None and str(BET_AMOUNT).strip() != "":
        try:
            bet_amount = float(BET_AMOUNT)
        except ValueError:
            print("BET_AMOUNT cấu hình trong file không hợp lệ.")
            return None
    else:
        bet_text = input("Số tiền cược cơ sở: ").strip()
        try:
            bet_amount = float(bet_text)
        except ValueError:
            print("Số tiền cược không hợp lệ.")
            return None
    if not math.isfinite(bet_amount) or bet_amount <= 0:
        print("Số tiền cược phải là số dương hữu hạn.")
        return None

    # 3. Asset type: CLI -> cấu hình trong file -> chọn tay
    raw_asset = args.asset_type if args.asset_type is not None else ASSET_TYPE
    if raw_asset is not None and str(raw_asset).strip() != "":
        asset_key = str(raw_asset).strip().upper()
        if asset_key in asset_options:
            asset_type = asset_options[asset_key]
        elif asset_key in CURRENCY_UNITS:
            asset_type = asset_key
        else:
            print("Đơn vị tiền không hợp lệ (chọn BUILD, USDT hoặc XWORLD).")
            return None
    else:
        print("Chọn đơn vị tiền: 1) BUILD  2) USDT  3) XWORLD")
        asset_choice = input("Lựa chọn [1]: ").strip() or "1"
        if asset_choice not in asset_options:
            print("Lựa chọn đơn vị tiền không hợp lệ.")
            return None
        asset_type = asset_options[asset_choice]

    # 4. AI branch: CLI -> cấu hình trong file -> chọn tay
    raw_ai = args.ai_to_follow if args.ai_to_follow is not None else AI_TO_FOLLOW
    if raw_ai is not None and str(raw_ai).strip() != "":
        ai_choice = str(raw_ai).strip().lower()
        if ai_choice in {"1", "2", "3", "5", "ai1", "ai2", "ai3", "adv"}:
            print("AI cũ không được hỗ trợ. Dùng arbiter, house, gambler hoặc skip.")
            return None
        if ai_choice not in ai_options:
            print("Lựa chọn AI không hợp lệ (chọn arbiter, house, gambler hoặc skip).")
            return None
    else:
        print("Chọn AI: arbiter | house | gambler | skip")
        ai_choice = input("Lựa chọn [arbiter]: ").strip().lower() or "arbiter"
        if ai_choice not in ai_options:
            print("Lựa chọn AI không hợp lệ.")
            return None

    # 5. Secret key: CLI -> cấu hình trong file -> biến môi trường -> getpass
    raw_secret = args.secret_key if args.secret_key is not None else SECRET_KEY
    secret_key = str(raw_secret).strip() if raw_secret is not None else ""
    if not secret_key:
        secret_key = os.environ.get("ESCAPE_SECRET_KEY", "").strip()
    if not secret_key:
        secret_key = getpass.getpass("Escape Master secret key (input hidden): ").strip()
    if not secret_key:
        print("Secret key không được để trống.")
        return None

    stop_loss = float(args.stop_loss if args.stop_loss is not None else STOP_LOSS)
    capital_preservation = float(
        args.capital_preservation if args.capital_preservation is not None else CAPITAL_PRESERVATION_THRESHOLD
    )
    if capital_preservation != 0:
        if capital_preservation > 0:
            print(
                "Cảnh báo: --capital-preservation được hiểu là ngưỡng lỗ; "
                "giá trị dương sẽ được chuẩn hóa thành số âm."
            )
        capital_preservation = -abs(capital_preservation)
    else:
        capital_preservation = 0.0
    skip_cutoff = max(10.8, min(18.0, float(
        args.skip_cutoff if args.skip_cutoff is not None else AI_SKIP_FALLBACK_COUNTDOWN_S
    )))
    observe_seconds = max(30.0, min(45.0, float(args.observe_seconds)))
    if args.max_rounds < 0 or args.max_session_minutes < 0:
        print("max-rounds và max-session-minutes không được âm.")
        return None
    return {
        "user_id": user_id,
        "secret_key": secret_key,
        "bet_amount": bet_amount,
        "asset_type": asset_type,
        "ai_to_follow": ai_choice,
        "stop_loss": stop_loss,
        "capital_preservation_threshold": capital_preservation,
        "skip_cutoff": skip_cutoff,
        "observe_seconds": observe_seconds,
        "max_rounds": int(args.max_rounds),
        "max_session_minutes": float(args.max_session_minutes),
        "take_profit": max(0.0, float(args.take_profit)),
        "allow_cutoff_fallback": bool(args.allow_cutoff_fallback),
        "max_bet_multiplier": min(1.0, max(0.0, float(args.max_bet_multiplier))),
        "skip_extreme": bool(args.skip_extreme),
        "gui": not args.cli,
    }


def main():
    config = resolve_runtime_config()
    if not config:
        return

    print(
        f"Khởi chạy GameBot | User ID: {config['user_id']} | "
        f"Cược cơ sở: {config['bet_amount']} {config['asset_type']} | "
        f"AI theo dõi: {config['ai_to_follow']} | "
        f"Max multiplier: {config['max_bet_multiplier']:.2f}x"
    )
    game_bot = GameBot(
        config["user_id"],
        config["secret_key"],
        config["bet_amount"],
        asset_type=config["asset_type"],
        ai_to_follow=config["ai_to_follow"],
        stop_loss=config["stop_loss"],
        capital_preservation_threshold=config["capital_preservation_threshold"],
        allow_skip_extreme=config["skip_extreme"],
        observe_seconds=config["observe_seconds"],
        skip_cutoff=config["skip_cutoff"],
        max_rounds=config["max_rounds"],
        max_session_minutes=config["max_session_minutes"],
        take_profit=config["take_profit"],
        allow_cutoff_fallback=config["allow_cutoff_fallback"],
        max_bet_multiplier=config["max_bet_multiplier"],
    )
    if config.get("gui", True):
        try:
            dashboard = GameBotDashboard(game_bot)
            game_bot.start()
            dashboard.run()
            return
        except Exception as e:
            logger.warning(f"GUI unavailable ({e}), falling back to CLI mode.")

    game_bot.start()
    try:
        while game_bot.is_alive():
            game_bot.join(timeout=1)
    except KeyboardInterrupt:
        game_bot.stop()
        game_bot.join()


if __name__ == "__main__":
    main()
