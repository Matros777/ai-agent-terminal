#!/usr/bin/env python3
"""
domino.py — логика игры в домино (double-six, 28 костей, 2 игрока).

Правила:
  • каждому по 7 костей, остальные 14 — базар;
  • первым ходит тот, у кого меньше сумма очков на руке;
  • ставить можно к любому из двух открытых концов;
  • нет хода — берём из базара, базар пуст — пропуск;
  • вышел из костей — победа; «рыба» — побеждает у кого меньше сумма.

Внутреннее представление цепочки: список костей слева направо, у каждой
кость хранится как (left_end, right_end), и соседние стыкуются:
board[i][1] == board[i+1][0]. Открытые концы: board[0][0] и board[-1][1].
"""

import random

Tile = tuple  # (a, b)


def full_set():
    return [(a, b) for a in range(7) for b in range(a, 7) if a <= b]


def hand_sum(hand):
    return sum(a + b for a, b in hand)


def tile_sum(t):
    return t[0] + t[1]


def _norm(t):
    return (min(t), max(t))


# Grid directions (x grows right, y grows down): E, S, W, N
DIRS = [(1, 0), (0, 1), (-1, 0), (0, -1)]
DIR_INDEX = {d: i for i, d in enumerate(DIRS)}


class DominoGame:
    def __init__(self, seed=None, lang="en"):
        self.lang = "ru" if str(lang).strip().lower() == "ru" else "en"
        self.rng = random.Random(seed)
        tiles = full_set()
        self.rng.shuffle(tiles)

        self.player = sorted(tiles[:7])
        self.agent = sorted(tiles[7:14])
        self.boneyard = tiles[14:]

        self.board = []          # [(l, r), ...] слева направо
        self.left = None
        self.right = None
        self.layout = []         # 2D placements: cells/halves/kind/tile/who
        self.occupied = set()    # occupied half-cells (x, y)
        self.ends = {}           # "left"/"right" -> {cell, out, num}
        self._msg_pair = ("", "")

        ps, asum = hand_sum(self.player), hand_sum(self.agent)
        if ps < asum:
            self.turn = "player"
            self.first = "player"
            self.first_reason = self._msg(f"у вас меньше очков ({ps} против {asum}) — ваш ход", f"you have fewer points ({ps} vs {asum}) — your turn")
        elif asum < ps:
            self.turn = "agent"
            self.first = "agent"
            self.first_reason = self._msg(f"у агента меньше очков ({asum} против {ps}) — он ходит первым", f"the agent has fewer points ({asum} vs {ps}) — it goes first")
        else:
            self.turn = self.rng.choice(["player", "agent"])
            self.first = self.turn
            self.first_reason = self._msg(f"равные очки ({ps}) — первым ходит {'вы' if self.turn == 'player' else 'агент'}", f"equal points ({ps}) — {'you go' if self.turn == 'player' else 'the agent goes'} first")

        self.winner = None
        self.message = self.first_reason
        self.moves = 0

        # соперник: "algo" или id модели
        self.brain = "algo"
        self.model = None
        self.agent_errors = 0
        self.agent_last_raw = ""
        self.history = []          # [{"who": "player"|"agent", "tile": [a,b], "side": ...}]

    # ---------- утилиты ----------
    def _t(self, ru, en):
        return en if self.lang == "en" else ru

    def _msg(self, ru, en):
        self._msg_pair = (ru, en)
        return en if self.lang == "en" else ru


    @staticmethod
    def _fits_end(tile, end):
        return end is not None and (tile[0] == end or tile[1] == end)

    @staticmethod
    def _add(a, b):
        return (a[0] + b[0], a[1] + b[1])

    def _first_plan(self, tile):
        a, b = _norm(tuple(tile))
        a, b = int(a), int(b)
        cells = [[0, 0], [1, 0]]
        halves = [{"x": 0, "y": 0, "v": a}, {"x": 1, "y": 0, "v": b}]
        return {
            "cells": cells, "halves": halves,
            "kind": "double" if a == b else "normal",
            "turn": "straight", "side": "left",
            "left_end": {"cell": [0, 0], "out": [-1, 0], "num": a},
            "right_end": {"cell": [1, 0], "out": [1, 0], "num": b},
            "endpoint": None,
        }

    def _valid_plans(self, side, tile, turn="auto"):
        a, b = _norm(tuple(tile))
        a, b = int(a), int(b)
        end = self.ends.get(side)
        if not end:
            return []
        q = tuple(end["cell"])
        d = tuple(end["out"])
        num = int(end["num"])
        if a != num and b != num:
            return []
        p = self._add(q, d)
        plans = []
        if a == b:
            # double is placed crosswise; the chain continues straight
            if a != num:
                return []
            di = DIR_INDEX.get(d, 0)
            perps = [("right", DIRS[(di + 1) % 4]), ("left", DIRS[(di - 1) % 4])]
            allow = perps if turn in ("auto", "straight", "cross") else [x for x in perps if x[0] == turn]
            for tname, perp in allow:
                p2 = self._add(p, perp)
                if p in self.occupied or p2 in self.occupied or p2 == q:
                    continue
                plans.append({
                    "cells": [[p[0], p[1]], [p2[0], p2[1]]],
                    "halves": [{"x": p[0], "y": p[1], "v": num}, {"x": p2[0], "y": p2[1], "v": num}],
                    "kind": "double", "turn": tname, "side": side,
                    "endpoint": {"cell": [p[0], p[1]], "out": [d[0], d[1]], "num": num},
                })
            return plans
        other = b if a == num else a
        di = DIR_INDEX.get(d, 0)
        if turn in ("straight", "left", "right"):
            choices = [turn]
        else:
            choices = ["straight", "right", "left"]
        for tname in choices:
            if tname == "straight":
                nd = d
            elif tname == "right":
                nd = DIRS[(di + 1) % 4]
            else:
                nd = DIRS[(di - 1) % 4]
            p2 = self._add(p, nd)
            if p in self.occupied or p2 in self.occupied or p2 == q:
                continue
            plans.append({
                "cells": [[p[0], p[1]], [p2[0], p2[1]]],
                "halves": [{"x": p[0], "y": p[1], "v": num}, {"x": p2[0], "y": p2[1], "v": other}],
                "kind": "normal", "turn": tname, "side": side,
                "endpoint": {"cell": [p2[0], p2[1]], "out": [nd[0], nd[1]], "num": other},
            })
        return plans

    def _choose_plan(self, tile, side="auto", turn="auto"):
        tile = _norm(tuple(tile))
        if self.left is None:
            if not self.occupied:
                return self._first_plan(tile), None
            return None, self._t("Нет свободного места", "No free space")
        want = side if side in ("left", "right") else None
        sides = [want] if want else ["left", "right"]
        any_fit = False
        for sd in sides:
            end_num = self.left if sd == "left" else self.right
            if not self._fits_end(tile, end_num):
                continue
            any_fit = True
            plans = self._valid_plans(sd, tile, turn)
            if not plans and turn not in ("auto", "straight", "left", "right"):
                plans = self._valid_plans(sd, tile, "auto")
            if plans:
                return plans[0], None
        if not any_fit:
            if want == "left":
                return None, self._t("Кость не подходит к левому концу", "Tile doesn't fit the left end")
            if want == "right":
                return None, self._t("Кость не подходит к правому концу", "Tile doesn't fit the right end")
            return None, self._t("Кость не подходит ни к одному концу", "Tile doesn't fit either end")
        return None, self._t("Нет свободного места для кости", "No free space for this tile")

    def _commit_plan(self, tile, side, plan, who):
        tile = _norm(tuple(tile))
        cells = [tuple(c) for c in plan["cells"]]
        for c in cells:
            self.occupied.add(c)
        rec = {"cells": [list(c) for c in cells],
               "halves": [dict(h) for h in plan["halves"]],
               "kind": plan["kind"], "tile": [int(tile[0]), int(tile[1])],
               "who": who, "side": side, "turn": plan["turn"]}
        self.layout.append(rec)
        if self.left is None:
            self.board = [(int(plan["left_end"]["num"]), int(plan["right_end"]["num"]))]
            self.left = int(plan["left_end"]["num"])
            self.right = int(plan["right_end"]["num"])
            self.ends = {"left": dict(plan["left_end"]), "right": dict(plan["right_end"])}
            return plan
        x, y = int(tile[0]), int(tile[1])
        if side == "left":
            if y == self.left:
                self.board.insert(0, (x, y)); self.left = x
            else:
                self.board.insert(0, (y, x)); self.left = y
        else:
            if x == self.right:
                self.board.append((x, y)); self.right = y
            else:
                self.board.append((y, x)); self.right = x
        self.ends[side] = dict(plan["endpoint"])
        return plan

    def _all_placements(self, hand, side=None):
        out = []
        if self.left is None:
            if self.occupied:
                return out
            for tile in sorted(hand):
                p = self._first_plan(tile)
                out.append({"tile": [int(tile[0]), int(tile[1])], "side": "left", "turn": "straight",
                            "cells": p["cells"], "halves": p["halves"], "kind": p["kind"]})
            return out
        sides = [side] if side in ("left", "right") else ["left", "right"]
        for tile in sorted(hand):
            for sd in sides:
                for p in self._valid_plans(sd, tile, "auto"):
                    out.append({"tile": [int(tile[0]), int(tile[1])], "side": sd, "turn": p["turn"],
                                "cells": p["cells"], "halves": p["halves"], "kind": p["kind"]})
        return out

    def _placeable_tiles(self, hand):
        return sorted({tuple(p["tile"]) for p in self._all_placements(hand)})

    def can_play(self, hand):
        return self._placeable_tiles(hand)

    def _check_win(self):
        if not self.player:
            self.winner = "player"
            self.message = self._msg("Вы выиграли — все кости выложены!", "You win — all tiles played!")
            return True
        if not self.agent:
            self.winner = "agent"
            self.message = self._msg("Агент выиграл — вышел из костей первым.", "The agent wins — it ran out of tiles first.")
            return True
        if not self.boneyard and not self.can_play(self.player) and not self.can_play(self.agent):
            ps, asum = hand_sum(self.player), hand_sum(self.agent)
            if ps < asum:
                self.winner = "player"
                self.message = self._msg(f"Рыба! У вас меньше очков ({ps} против {asum}) — победа.", f"Blocked! You have fewer points ({ps} vs {asum}) — you win.")
            elif asum < ps:
                self.winner = "agent"
                self.message = self._msg(f"Рыба! У агента меньше очков ({asum} против {ps}) — он победил.", f"Blocked! The agent has fewer points ({asum} vs {ps}) — it wins.")
            else:
                self.winner = "draw"
                self.message = self._msg(f"Рыба и равные очки ({ps}) — ничья.", f"Blocked with equal points ({ps}) — draw.")
            return True
        return False

    # ---------- ходы игрока ----------

    def play_player(self, tile, side="auto", turn="auto"):
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "player":
            return {"ok": False, "error": self._t("Сейчас ход агента", "It's the agent's turn")}

        tile = _norm(tuple(tile))
        if tile not in self.player:
            return {"ok": False, "error": self._t("Такой кости нет на руке", "You don't have that tile")}

        if self.left is None:
            plan = self._first_plan(tile)
            self.player.remove(tile)
            self._commit_plan(tile, "left", plan, "player")
            self.moves += 1
            self.history.append({"who": "player", "tile": list(tile), "side": "left", "turn": "straight"})
            self.message = self._msg("Вы начали игру.", "You started the game.")
            self.turn = "agent"
            self._check_win()
            return {"ok": True, "side": "left", "turn": "straight"}

        plan, err = self._choose_plan(tile, side, turn)
        if not plan:
            return {"ok": False, "error": err}
        self.player.remove(tile)
        plan = self._commit_plan(tile, plan["side"], plan, "player")
        self.moves += 1
        self.history.append({"who": "player", "tile": list(tile), "side": plan["side"], "turn": plan["turn"]})
        self.message = self._msg("Ваш ход принят.", "Move accepted.")
        self.turn = "agent"
        self._check_win()
        return {"ok": True, "side": plan["side"], "turn": plan["turn"]}

    def draw_player(self):
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "player":
            return {"ok": False, "error": self._t("Сейчас ход агента", "It's the agent's turn")}
        if not self.boneyard:
            return {"ok": False, "error": self._t("Базар пуст — пропускайте ход", "Boneyard is empty — pass your turn")}
        if self.can_play(self.player):
            return {"ok": False, "error": self._t("У вас есть ход — берите только если ходов нет", "You have a move — draw only when you cannot play")}
        tile = self.boneyard.pop()
        self.player.append(tile)
        self.player.sort()
        self.message = self._msg(f"Взяли кость из базара: {tile[0]}:{tile[1]}", f"Drew a tile from the boneyard: {tile[0]}:{tile[1]}")
        return {"ok": True, "tile": tile}

    def pass_player(self):
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "player":
            return {"ok": False, "error": self._t("Сейчас ход агента", "It's the agent's turn")}
        if self.can_play(self.player):
            return {"ok": False, "error": self._t("У вас есть ход — пропускать нельзя", "You have a move — you cannot pass")}
        if self.boneyard:
            return {"ok": False, "error": self._t("Сначала возьмите кость из базара", "Draw a tile from the boneyard first")}
        self.message = self._msg("Вы пропустили ход.", "You passed.")
        self.turn = "agent"
        self._check_win()
        return {"ok": True}

    # ---------- ходы агента ----------

    def _agent_choose(self):
        if not self.agent:
            return None
        moves = self._all_placements(self.agent)
        if not moves:
            return None

        def score(m):
            t = m["tile"]
            return (30 if t[0] == t[1] else 0) + tile_sum(t)

        moves.sort(key=score, reverse=True)
        m = moves[0]
        return (tuple(m["tile"]), m["side"], m["turn"])

    def agent_legal_moves(self):
        """Legal agent moves with 2D placement options."""
        return [{"tile": p["tile"], "side": p["side"], "turn": p["turn"]}
                for p in self._all_placements(self.agent)]

    def apply_agent_move(self, tile, side="auto", turn="auto"):
        """Apply the agent's move (used by the algorithm and by the LLM)."""
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "agent":
            return {"ok": False, "error": self._t("Сейчас не ход агента", "It's not the agent's turn")}

        tile = _norm(tuple(tile))
        if tile not in self.agent:
            return {"ok": False, "error": self._t("Такой кости нет у агента", "The agent doesn't have that tile")}

        if self.left is None:
            plan = self._first_plan(tile)
            self.agent.remove(tile)
            self._commit_plan(tile, "left", plan, "agent")
            self.moves += 1
            self.history.append({"who": "agent", "tile": list(tile), "side": "left", "turn": "straight"})
            self.message = self._msg("Агент начал игру.", "The agent started the game.")
            self.turn = "player"
            self._check_win()
            return {"ok": True, "action": "play", "tile": list(tile), "side": "left", "turn": "straight"}

        plan, err = self._choose_plan(tile, side, turn)
        if not plan:
            return {"ok": False, "error": err}
        self.agent.remove(tile)
        plan = self._commit_plan(tile, plan["side"], plan, "agent")
        if plan["side"] == "left":
            self.message = self._msg(f"Агент поставил {tile[0]}:{tile[1]} влево", f"The agent played {tile[0]}:{tile[1]} to the left")
        else:
            self.message = self._msg(f"Агент поставил {tile[0]}:{tile[1]} вправо", f"The agent played {tile[0]}:{tile[1]} to the right")
        self.moves += 1
        self.history.append({"who": "agent", "tile": list(tile), "side": plan["side"], "turn": plan["turn"]})
        self.turn = "player"
        self._check_win()
        return {"ok": True, "action": "play", "tile": list(tile), "side": plan["side"], "turn": plan["turn"]}

    def agent_draw(self):
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if not self.boneyard:
            return {"ok": False, "error": self._t("Базар пуст", "Boneyard is empty")}
        tile = self.boneyard.pop()
        self.agent.append(tile)
        self.agent.sort()
        self.message = self._msg("Агент взял кость из базара.", "The agent drew a tile from the boneyard.")
        return {"ok": True, "action": "draw"}

    def agent_pass(self):
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.boneyard:
            return {"ok": False, "error": self._t("Сначала добор из базара", "Draw from the boneyard first")}
        self.message = self._msg("Агент пропустил ход — нет подходящих костей.", "The agent passed — no fitting tiles.")
        self.turn = "player"
        self._check_win()
        return {"ok": True, "action": "pass"}

    def play_agent(self):
        """Один шаг алгоритмического агента: ход / добор / пропуск."""
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "agent":
            return {"ok": False, "error": self._t("Сейчас ваш ход", "It's your turn")}

        choice = self._agent_choose()
        if choice:
            tile, side, turn = choice
            return self.apply_agent_move(tile, side, turn)

        if self.boneyard:
            return self.agent_draw()

        return self.agent_pass()

    def auto_agent(self, limit=12):
        actions = []
        for _ in range(limit):
            if self.turn != "agent" or self.winner:
                break
            r = self.play_agent()
            if not r.get("ok"):
                break
            actions.append({k: r[k] for k in ("action", "tile", "side", "turn") if k in r})
        return actions

    # ---------- состояние ----------

    def state(self, reveal=False):
        return {
            "player_hand": [list(t) for t in self.player],
            "agent_count": len(self.agent),
            "agent_hand": [list(t) for t in self.agent] if reveal else None,
            "chain": [list(t) for t in self.board],
            "layout": self.layout,
            "ends": {k: {"cell": list(v["cell"]), "out": list(v["out"]), "num": int(v["num"])}
                     for k, v in self.ends.items()},
            "placements": self._all_placements(self.player) if ((not self.winner) and self.turn == "player") else [],
            "left": self.left,
            "right": self.right,
            "boneyard": len(self.boneyard),
            "turn": self.turn,
            "winner": self.winner,
            "player_score": hand_sum(self.player),
            "agent_score": hand_sum(self.agent),
            "player_left": len(self.player),
            "agent_left": len(self.agent),
            "player_can_play": [list(t) for t in self.can_play(self.player)] if not self.winner else [],
            "message": (self._msg_pair[1] if self.lang == "en" else self._msg_pair[0]) or self.message,
            "first": self.first,
            "moves": self.moves,
            "brain": self.brain,
            "model": self.model,
            "agent_errors": self.agent_errors,
            "agent_last_raw": self.agent_last_raw,
            "agent_last_prompt": getattr(self, "agent_last_prompt", ""),
            "history": self.history[-12:],
            "agent_legal": self.agent_legal_moves() if self.turn == "agent" and not self.winner else [],
        }
