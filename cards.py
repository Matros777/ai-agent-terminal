# -*- coding: utf-8 -*-
"""Card games for AI Agent Terminal: Durak (36-card) and Blackjack 21.

All user-facing messages are bilingual (RU/EN) and follow the `lang` field,
which the server sets from the client on every call. Player 0 is the human
(or model 1 in model-vs-model), player 1 is the opponent (or model 2).
"""

from __future__ import annotations

import json
import random

SUITS = ["spade", "heart", "diamond", "club"]
SUIT_SYM = {"spade": "♠", "heart": "♥", "diamond": "♦", "club": "♣"}
RANKS36 = [6, 7, 8, 9, 10, 11, 12, 13, 14]
RANKS52 = list(range(2, 15))
RANKS = RANKS52  # parser accepts 2..14; concrete deck depends on the game / mode
RANK_NAME = {2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "10",
             11: "J", 12: "Q", 13: "K", 14: "A"}
FILE_RANK = {2: "2", 3: "3", 4: "4", 5: "5", 6: "6", 7: "7", 8: "8", 9: "9", 10: "10",
             11: "jack", 12: "queen", 13: "king", 14: "1"}


def card_file(card) -> str:
    r, s = int(card[0]), int(card[1])
    return f"{SUITS[s]}_{FILE_RANK[r]}.png"


def card_label(card) -> str:
    r, s = int(card[0]), int(card[1])
    return f"{RANK_NAME[r]}{SUIT_SYM[SUITS[s]]}"


def card_json(card) -> list:
    return [int(card[0]), int(card[1])]


def _parse_card(value):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            r, s = int(value[0]), int(value[1])
        except Exception:
            return None
        if r in RANKS and 0 <= s <= 3:
            return (r, s)
        return None
    if isinstance(value, str):
        v = value.strip().upper().replace("10", "T")
        sym_map = {"S": 0, "H": 1, "D": 2, "C": 3, "♠": 0, "♥": 1, "♦": 2, "♣": 3}
        name_map = {"2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9,
                    "T": 10, "J": 11, "Q": 12, "K": 13, "A": 14}
        if len(v) >= 2 and v[0] in name_map and v[1] in sym_map:
            return (name_map[v[0]], sym_map[v[1]])
    return None


class BaseCardsGame:
    game = ""

    def __init__(self, lang="en", brains=None, models=None, seed=None):
        self.lang = "ru" if str(lang or "").strip().lower() == "ru" else "en"
        self.brains = list(brains or ["human", "algo"])
        self.models = list(models or [None, None])
        if len(self.brains) < 2:
            self.brains = ["human", "algo"]
        if len(self.models) < 2:
            self.models = [None, None]
        self.spectator = all(b != "human" for b in self.brains)
        self.rng = random.Random(seed)
        self._msg_pair = ("", "")
        self.winner = None
        self.actor = None
        self.deck = []

    # ---- localization helpers ----
    def _t(self, ru, en):
        return en if self.lang == "en" else ru

    def _msg(self, ru, en):
        self._msg_pair = (ru, en)
        return en if self.lang == "en" else ru

    def message_now(self):
        return self._msg_pair[1] if self.lang == "en" else self._msg_pair[0]

    def is_human(self, idx):
        return self.brains[idx] == "human"

    def _name(self, idx):
        if self.is_human(idx):
            return self._t("Вы", "You")
        if self.brains[idx] == "algo":
            return self._t("Алгоритм", "Algorithm")
        return self.models[idx] or self._t("Модель", "Model")

    def _turn_text(self, idx):
        if self.is_human(idx):
            return self._t("Ваш ход.", "Your turn.")
        return self._t(f"Ход: {self._name(idx)}.", f"{self._name(idx)}'s turn.")

    def _deck(self, ranks):
        deck = [(r, s) for s in range(4) for r in ranks]
        self.rng.shuffle(deck)
        return deck

    def _deck36(self):
        return self._deck(RANKS36)

    def _sort_hand(self, idx):
        self.hands[idx].sort(key=lambda c: (c[1], c[0]))

    def legal_actions(self, idx=None):
        return []

    def apply_action(self, idx, action):
        return {"ok": False, "error": self._t("Недопустимое действие", "Invalid action")}

    def algo_action(self, idx):
        acts = self.legal_actions(idx)
        return acts[0] if acts else None

    def model_messages(self, idx):
        return [
            {"role": "system", "content": "You are a card game player. Reply with ONE JSON object only, no extra text."},
            {"role": "user", "content": "Choose the best legal action. Reply JSON."},
        ]

    def state(self):
        return {"game": self.game, "lang": self.lang, "winner": self.winner}


# ============================================================================
# Durak (подкидной дурак, 36 cards)
# ============================================================================
class DurakGame(BaseCardsGame):
    game = "durak"

    def __init__(self, lang="en", brains=None, models=None, seed=None):
        super().__init__(lang=lang, brains=brains, models=models, seed=seed)
        deck = self._deck36()
        self.trump_card = deck[-1]
        self.trump_suit = self.trump_card[1]
        self.hands = [[], []]
        for _ in range(6):
            self.hands[0].append(deck.pop(0))
            self.hands[1].append(deck.pop(0))
        self.deck = deck
        self._sort_hand(0)
        self._sort_hand(1)
        self.table = []      # [{"attack": card, "defense": card|None}]
        self.discard = []    # beaten/taken cards
        self.moves = 0

        def low_trump(hand):
            vals = [c[0] for c in hand if c[1] == self.trump_suit]
            return min(vals) if vals else None

        l0, l1 = low_trump(self.hands[0]), low_trump(self.hands[1])
        if l0 is None and l1 is None:
            self.attacker = 0
        elif l1 is None:
            self.attacker = 0
        elif l0 is None:
            self.attacker = 1
        else:
            self.attacker = 0 if l0 < l1 else 1
        self.phase = "attack"
        self.actor = self.attacker
        if self.is_human(self.attacker):
            self._msg(
                f"Козырь: {card_label(self.trump_card)}. Ваш ход — атакуйте.",
                f"Trump: {card_label(self.trump_card)}. Your turn — attack.",
            )
        else:
            self._msg(
                f"Козырь: {card_label(self.trump_card)}. Ходит {self._name(self.attacker)}.",
                f"Trump: {card_label(self.trump_card)}. {self._name(self.attacker)} attacks first.",
            )

    def _beats(self, attack, defense):
        if defense[1] == self.trump_suit and attack[1] != self.trump_suit:
            return True
        if defense[1] == attack[1]:
            return defense[0] > attack[0]
        return False

    def legal_actions(self, idx=None):
        if self.winner is not None:
            return []
        if idx is None:
            idx = self.actor
        if idx != self.actor:
            return []
        if self.phase == "attack":
            acts = []
            hand = self.hands[self.attacker]
            if len(self.table) < 6:
                if not self.table:
                    cards = list(hand)
                else:
                    ranks = set()
                    for p in self.table:
                        ranks.add(p["attack"][0])
                        if p.get("defense"):
                            ranks.add(p["defense"][0])
                    cards = [c for c in hand if c[0] in ranks]
                for c in cards:
                    acts.append({"type": "attack", "card": card_json(c)})
            if self.table and all(p.get("defense") is not None for p in self.table):
                acts.append({"type": "done"})
            return acts
        if self.phase == "defend":
            pending = self.table[-1]["attack"]
            acts = [{"type": "defend", "card": card_json(c)}
                    for c in self.hands[idx] if self._beats(pending, c)]
            acts.append({"type": "take"})
            return acts
        return []

    def _draw_all(self):
        for i in (self.attacker, 1 - self.attacker):
            while len(self.hands[i]) < 6 and self.deck:
                self.hands[i].append(self.deck.pop(0))
            self._sort_hand(i)

    def _check_end(self):
        if not self.hands[0] and not self.hands[1]:
            self.winner = "draw"
        elif not self.hands[0]:
            self.winner = 0
        elif not self.hands[1]:
            self.winner = 1
        if self.winner is not None:
            self.phase = "over"
            self.actor = None
            if self.winner == "draw":
                self._msg("Ничья — оба вышли из костей.", "Draw — both players ran out of cards.")
            elif self.is_human(self.winner):
                self._msg("Вы выиграли — вышли из костей первым!", "You win — you ran out of cards first!")
            else:
                self._msg(f"{self._name(self.winner)} выигрывает — выходит из костей первым.",
                          f"{self._name(self.winner)} wins — ran out of cards first.")

    def _legal_card(self, legal, typ, card):
        for a in legal:
            if a.get("type") == typ and tuple(a.get("card") or []) == tuple(card):
                return True
        return False

    def apply_action(self, idx, action):
        if self.winner is not None:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if idx != self.actor:
            return {"ok": False, "error": self._t("Сейчас не ваш ход", "Not your turn")}
        if not isinstance(action, dict):
            return {"ok": False, "error": self._t("Некорректное действие", "Invalid action")}
        typ = str(action.get("type") or "").strip().lower()
        legal = self.legal_actions(idx)
        if typ == "attack":
            card = _parse_card(action.get("card"))
            if not card or not self._legal_card(legal, "attack", card):
                return {"ok": False, "error": self._t("Нельзя пойти этой картой", "Cannot attack with this card")}
            self.hands[idx].remove(card)
            self.table.append({"attack": card, "defense": None})
            self.moves += 1
            self.phase = "defend"
            self.actor = 1 - self.attacker
            if self.is_human(self.attacker):
                ru = f"Вы ходите {card_label(card)}. "
                en = f"You attack with {card_label(card)}. "
            else:
                ru = f"{self._name(self.attacker)} ходит {card_label(card)}. "
                en = f"{self._name(self.attacker)} attacks with {card_label(card)}. "
            if self.is_human(self.actor):
                ru += "Отбейтесь картой или возьмите."
                en += "Defend with a card or take."
            else:
                ru += f"{self._name(self.actor)} отбивается или берёт."
                en += f"{self._name(self.actor)}: defend or take."
            self._msg(ru, en)
            return {"ok": True}
        if typ == "defend":
            card = _parse_card(action.get("card"))
            if not card or not self._legal_card(legal, "defend", card):
                return {"ok": False, "error": self._t("Эта карта не бьёт", "This card cannot beat the attack")}
            self.hands[idx].remove(card)
            self.table[-1]["defense"] = card
            self.moves += 1
            self.phase = "attack"
            self.actor = self.attacker
            if self.is_human(idx):
                ru = f"Вы отбились картой {card_label(card)}. "
                en = f"You beat with {card_label(card)}. "
            else:
                ru = f"{self._name(idx)} отбивается картой {card_label(card)}. "
                en = f"{self._name(idx)} beats with {card_label(card)}. "
            self._msg(ru + self._turn_text(self.attacker), en + self._turn_text(self.attacker))
            return {"ok": True}
        if typ == "take":
            if not any(a.get("type") == "take" for a in legal):
                return {"ok": False, "error": self._t("Сейчас нельзя брать", "Cannot take now")}
            taken = []
            for p in self.table:
                taken.append(p["attack"])
                if p.get("defense"):
                    taken.append(p["defense"])
            self.hands[idx].extend(taken)
            self._sort_hand(idx)
            self.table = []
            self.moves += 1
            self._check_end()
            if self.winner is None:
                self.phase = "attack"
                self.actor = self.attacker
                self._draw_all()
            if self.winner is None:
                ru_who = "Вы берёте карты." if self.is_human(idx) else f"{self._name(idx)} берёт карты."
                en_who = "You take the cards." if self.is_human(idx) else f"{self._name(idx)} takes the cards."
                self._msg(ru_who + " " + self._turn_text(self.attacker), en_who + " " + self._turn_text(self.attacker))
            return {"ok": True}
        if typ == "done":
            if not any(a.get("type") == "done" for a in legal):
                return {"ok": False, "error": self._t("Сейчас нельзя закончить ход", "Cannot finish the turn now")}
            beaten = []
            for p in self.table:
                beaten.append(p["attack"])
                if p.get("defense"):
                    beaten.append(p["defense"])
            self.discard.extend(beaten)
            self.table = []
            self.moves += 1
            self._check_end()
            if self.winner is None:
                self.attacker = 1 - self.attacker
                self.phase = "attack"
                self.actor = self.attacker
                self._draw_all()
            if self.winner is None:
                self._msg("Ход отбит. " + self._turn_text(self.attacker),
                          "Attack beaten. " + self._turn_text(self.attacker))
            return {"ok": True}
        return {"ok": False, "error": self._t("Неизвестное действие", "Unknown action")}

    def algo_action(self, idx):
        legal = self.legal_actions(idx)
        if not legal:
            return None
        if self.phase == "attack":
            attacks = [tuple(a["card"]) for a in legal if a.get("type") == "attack"]
            can_done = any(a.get("type") == "done" for a in legal)
            if not self.table:
                if not attacks:
                    return {"type": "done"} if can_done else None
                attacks.sort(key=lambda c: (c[1] == self.trump_suit, c[0]))
                return {"type": "attack", "card": card_json(attacks[0])}
            if attacks:
                non_trump = [c for c in attacks if c[1] != self.trump_suit]
                non_trump.sort(key=lambda c: c[0])
                if len(self.table) < 6 and non_trump and non_trump[0][0] <= 10:
                    return {"type": "attack", "card": card_json(non_trump[0])}
                if len(self.table) < 2:
                    attacks.sort(key=lambda c: (c[1] == self.trump_suit, c[0]))
                    return {"type": "attack", "card": card_json(attacks[0])}
            if can_done:
                return {"type": "done"}
            if attacks:
                attacks.sort(key=lambda c: (c[1] == self.trump_suit, c[0]))
                return {"type": "attack", "card": card_json(attacks[0])}
            return None
        # defend
        pending = self.table[-1]["attack"]
        defs = [tuple(a["card"]) for a in legal if a.get("type") == "defend"]
        if defs:
            defs.sort(key=lambda c: (c[1] == self.trump_suit, c[0]))
            best = defs[0]
            # avoid spending a lone high trump on a low non-trump card when holding many cards
            if (best[1] == self.trump_suit and pending[1] != self.trump_suit
                    and pending[0] <= 9 and len(self.hands[idx]) >= 5):
                return {"type": "take"}
            return {"type": "defend", "card": card_json(best)}
        return {"type": "take"}

    def model_messages(self, idx):
        hand = ", ".join(card_label(c) for c in self.hands[idx]) or "-"
        table_txt = "; ".join(
            f"{card_label(p['attack'])} -> {card_label(p['defense']) if p.get('defense') else '?'}"
            for p in self.table
        ) or "empty"
        legal = self.legal_actions(idx)
        my_name = self._name(idx)
        prompt = (
            "Game: Russian Durak (podkidnoy, 36-card deck, 6-card hands, trump beats non-trump, "
            "higher rank of the same suit beats; attacker adds cards of ranks already on the table).\n"
            f"You are player {my_name} (index {idx}). Trump: {card_label(self.trump_card)} ({self.trump_suit}).\n"
            f"Phase: {self.phase}. You are {'attacker' if idx == self.attacker else 'defender'}.\n"
            f"Your hand: {hand}\n"
            f"Table: {table_txt}\n"
            f"Deck left: {len(self.deck)}; opponent cards: {len(self.hands[1 - idx])}\n"
            "Legal actions (choose exactly one):\n" + json.dumps(legal) + "\n"
            'Reply with ONE JSON object only: {"type":"attack","card":[rank,suit]} or '
            '{"type":"defend","card":[rank,suit]} or {"type":"take"} or {"type":"done"}. '
            'rank: 6-10,11=J,12=Q,13=K,14=A; suit: 0=spades,1=hearts,2=diamonds,3=clubs.'
        )
        return [
            {"role": "system", "content": "You are a strong Durak player. Reply with JSON only, no explanations."},
            {"role": "user", "content": prompt},
        ]

    def state(self):
        reveal_opp = self.spectator or (self.winner is not None)
        own_visible = self.spectator or self.is_human(0) or (self.winner is not None)
        return {
            "game": self.game,
            "lang": self.lang,
            "spectator": self.spectator,
            "brains": self.brains,
            "models": self.models,
            "phase": self.phase,
            "attacker": self.attacker,
            "defender": 1 - self.attacker,
            "actor": self.actor,
            "actor_is_human": (self.winner is None) and (self.actor is not None) and self.is_human(self.actor),
            "human_index": 0 if self.is_human(0) else (1 if self.is_human(1) else None),
            "player_hand": [card_json(c) for c in self.hands[0]] if own_visible else [],
            "opponent_hand": [card_json(c) for c in self.hands[1]] if reveal_opp else [],
            "hand_counts": [len(self.hands[0]), len(self.hands[1])],
            "table": [{"attack": card_json(p["attack"]),
                       "defense": card_json(p["defense"]) if p.get("defense") else None}
                      for p in self.table],
            "pending_attack": card_json(self.table[-1]["attack"]) if (self.table and self.table[-1].get("defense") is None) else None,
            "deck_count": len(self.deck),
            "trump_card": card_json(self.trump_card),
            "trump_suit": self.trump_suit,
            "discard_count": len(self.discard),
            "moves": self.moves,
            "winner": self.winner,
            "message": self.message_now(),
            "legal": self.legal_actions() if ((self.winner is None) and self.actor is not None and self.is_human(self.actor)) else [],
        }


# ============================================================================
# Blackjack 21 (очко, 36 cards)
# ============================================================================
class BlackjackGame(BaseCardsGame):
    game = "blackjack"

    def __init__(self, lang="en", brains=None, models=None, seed=None, deck_mode="36"):
        super().__init__(lang=lang, brains=brains, models=models, seed=seed)
        self.deck_mode = "52" if str(deck_mode or "36").strip() == "52" else "36"
        self.deck = self._deck(RANKS52 if self.deck_mode == "52" else RANKS36)
        self.hands = [[], []]
        for _ in range(2):
            self.hands[0].append(self.deck.pop(0))
            self.hands[1].append(self.deck.pop(0))
        self.phase = "turn"
        self.actor = 0
        self.round = 1
        if self.spectator:
            self._msg(
                f"Раздача. {self._name(0)}: {self._hand_txt(0)} ({self.total(self.hands[0])}). Ход: {self._name(0)}.",
                f"Dealt. {self._name(0)}: {self._hand_txt(0)} ({self.total(self.hands[0])}). Turn: {self._name(0)}.",
            )
        else:
            self._msg(
                f"Раздача. Ваши карты: {self._hand_txt(0)} ({self.total(self.hands[0])}). Ваш ход.",
                f"Dealt. Your cards: {self._hand_txt(0)} ({self.total(self.hands[0])}). Your turn.",
            )

    @staticmethod
    def total(hand):
        s = 0
        aces = 0
        for r, _suit in hand:
            if r == 14:
                s += 11
                aces += 1
            elif r >= 11:
                s += 10
            else:
                s += r
        while s > 21 and aces > 0:
            s -= 10
            aces -= 1
        return s

    def _hand_txt(self, idx):
        return ", ".join(card_label(c) for c in self.hands[idx]) or "-"

    def legal_actions(self, idx=None):
        if self.winner is not None:
            return []
        if idx is None:
            idx = self.actor
        if idx != self.actor:
            return []
        return [{"type": "hit"}, {"type": "stand"}]

    def _finish_compare(self):
        t0, t1 = self.total(self.hands[0]), self.total(self.hands[1])
        if t0 > 21 and t1 > 21:
            self.winner = "draw"
        elif t0 > 21:
            self.winner = 1
        elif t1 > 21:
            self.winner = 0
        elif t0 > t1:
            self.winner = 0
        elif t1 > t0:
            self.winner = 1
        else:
            self.winner = "draw"
        self.phase = "over"
        self.actor = None
        if self.winner == "draw":
            self._msg(f"Ничья: {t0} : {t1}.", f"Draw: {t0} : {t1}.")
        elif self.is_human(self.winner):
            self._msg(f"Вы выиграли: {t0} : {t1}.", f"You win: {t0} : {t1}.")
        else:
            self._msg(f"{self._name(self.winner)} выигрывает: {t0} : {t1}.",
                      f"{self._name(self.winner)} wins: {t0} : {t1}.")

    def apply_action(self, idx, action):
        if self.winner is not None:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if idx != self.actor:
            return {"ok": False, "error": self._t("Сейчас не ваш ход", "Not your turn")}
        if not isinstance(action, dict):
            return {"ok": False, "error": self._t("Некорректное действие", "Invalid action")}
        typ = str(action.get("type") or "").strip().lower()
        if typ not in ("hit", "stand"):
            return {"ok": False, "error": self._t("Неизвестное действие", "Unknown action")}
        if typ == "hit":
            if not self.deck:
                typ = "stand"
            else:
                card = self.deck.pop(0)
                self.hands[idx].append(card)
                tot = self.total(self.hands[idx])
                if tot > 21:
                    self.winner = 1 - idx
                    self.phase = "over"
                    self.actor = None
                    if self.is_human(idx):
                        self._msg(
                            f"Вы берёте {card_label(card)} → перебор ({tot}). Вы проиграли.",
                            f"You draw {card_label(card)} → bust ({tot}). You lose.",
                        )
                    elif self.is_human(1 - idx):
                        self._msg(
                            f"{self._name(idx)} берёт {card_label(card)} → перебор ({tot}). Вы выиграли!",
                            f"{self._name(idx)} draws {card_label(card)} → bust ({tot}). You win!",
                        )
                    else:
                        self._msg(
                            f"{self._name(idx)} берёт {card_label(card)} → перебор ({tot}). {self._name(1 - idx)} выигрывает.",
                            f"{self._name(idx)} draws {card_label(card)} → bust ({tot}). {self._name(1 - idx)} wins.",
                        )
                    return {"ok": True}
                if self.is_human(idx):
                    self._msg(
                        f"Вы берёте {card_label(card)}. Карты: {self._hand_txt(idx)} ({tot}).",
                        f"You draw {card_label(card)}. Hand: {self._hand_txt(idx)} ({tot}).",
                    )
                else:
                    self._msg(
                        f"{self._name(idx)} берёт {card_label(card)}. Карты: {self._hand_txt(idx)} ({tot}).",
                        f"{self._name(idx)} draws {card_label(card)}. Hand: {self._hand_txt(idx)} ({tot}).",
                    )
                return {"ok": True}
        # stand
        if idx == 0:
            self.actor = 1
            if self.is_human(0):
                self._msg(
                    f"Вы: хватит ({self.total(self.hands[0])}). " + self._turn_text(1),
                    f"You stand ({self.total(self.hands[0])}). " + self._turn_text(1),
                )
            else:
                self._msg(
                    f"{self._name(0)}: хватит ({self.total(self.hands[0])}). " + self._turn_text(1),
                    f"{self._name(0)} stands ({self.total(self.hands[0])}). " + self._turn_text(1),
                )
        else:
            self._finish_compare()
        return {"ok": True}

    def algo_action(self, idx):
        if self.total(self.hands[idx]) < 17:
            return {"type": "hit"}
        return {"type": "stand"}

    def model_messages(self, idx):
        tot = self.total(self.hands[idx])
        legal = self.legal_actions(idx)
        opp_visible = "?"
        deck_txt = "52-card deck 2-A (small cards 2-5 included)" if self.deck_mode == "52" else "36-card deck 6-A"
        prompt = (
            f"Game: Blackjack 21 ({deck_txt}; 2-10 face value, J/Q/K=10, Ace=11 or 1; bust over 21 loses).\n"
            f"You are player {self._name(idx)} (index {idx}). Deck left: {len(self.deck)}.\n"
            f"Your hand: {self._hand_txt(idx)} (total {tot}).\n"
            f"Opponent cards: {len(self.hands[1 - idx])} (hidden).\n"
            "Legal actions (choose exactly one):\n" + json.dumps(legal) + "\n"
            'Reply with ONE JSON object only: {"type":"hit"} or {"type":"stand"}.'
        )
        return [
            {"role": "system", "content": "You are a strong Blackjack 21 player. Reply with JSON only, no explanations."},
            {"role": "user", "content": prompt},
        ]

    def state(self):
        reveal_opp = self.spectator or (self.winner is not None)
        own_visible = self.spectator or self.is_human(0) or (self.winner is not None)
        return {
            "game": self.game,
            "lang": self.lang,
            "spectator": self.spectator,
            "brains": self.brains,
            "models": self.models,
            "deck_mode": self.deck_mode,
            "phase": self.phase,
            "actor": self.actor,
            "actor_is_human": (self.winner is None) and (self.actor is not None) and self.is_human(self.actor),
            "human_index": 0 if self.is_human(0) else (1 if self.is_human(1) else None),
            "player_hand": [card_json(c) for c in self.hands[0]] if own_visible else [],
            "opponent_hand": [card_json(c) for c in self.hands[1]] if reveal_opp else [],
            "hand_counts": [len(self.hands[0]), len(self.hands[1])],
            "player_total": self.total(self.hands[0]) if own_visible else None,
            "opponent_total": self.total(self.hands[1]) if reveal_opp else None,
            "deck_count": len(self.deck),
            "winner": self.winner,
            "message": self.message_now(),
            "legal": self.legal_actions() if ((self.winner is None) and self.actor is not None and self.is_human(self.actor)) else [],
        }


# ============================================================================
# Factory
# ============================================================================
def normalize_mode(mode: str) -> str:
    m = str(mode or "algo").strip().lower()
    if m in ("vs_model", "model", "ai"):
        return "model"
    if m in ("model_vs_model", "models", "model-vs-model", "spectate"):
        return "model_vs_model"
    return "algo"


def create_game(game="durak", mode="algo", model=None, model1=None, model2=None, lang="en", seed=None, deck_mode=None):
    """Returns (game_obj, error_code). error_code is None on success."""
    gname = str(game or "durak").strip().lower()
    if gname in ("durak", "fool", "дурак"):
        cls = DurakGame
    elif gname in ("blackjack", "21", "ochko", "очко"):
        cls = BlackjackGame
    else:
        return None, "bad_game"
    mode = normalize_mode(mode)
    if mode == "model_vs_model":
        if not model1 or not model2:
            return None, "need_two_models"
        brains = ["model", "model"]
        models = [str(model1), str(model2)]
    elif mode == "model":
        if not model:
            return None, "need_model"
        brains = ["human", "model"]
        models = [None, str(model)]
    else:
        brains = ["human", "algo"]
        models = [None, None]
    try:
        if cls is BlackjackGame:
            return cls(lang=lang, brains=brains, models=models, seed=seed, deck_mode=deck_mode or "36"), None
        return cls(lang=lang, brains=brains, models=models, seed=seed), None
    except Exception as e:
        return None, "create_error: " + str(e)
