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

    def can_play(self, hand):
        if self.left is None:
            return list(hand)
        return [t for t in hand if self._fits_end(t, self.left) or self._fits_end(t, self.right)]

    def _place_first(self, tile):
        a, b = tile
        self.board = [(a, b)]
        self.left, self.right = a, b

    def _place_left(self, tile):
        """Поставить кость к левому концу. tile — как на руке."""
        x, y = tile
        end = self.left
        if y == end:
            # (x, y): y стыкуется с цепочкой, наружу смотрит x
            self.board.insert(0, (x, y))
            self.left = x
        else:  # x == end
            self.board.insert(0, (y, x))
            self.left = y

    def _place_right(self, tile):
        """Поставить кость к правому концу."""
        x, y = tile
        end = self.right
        if x == end:
            self.board.append((x, y))
            self.right = y
        else:  # y == end
            self.board.append((y, x))
            self.right = x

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

    def play_player(self, tile, side="auto"):
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "player":
            return {"ok": False, "error": self._t("Сейчас ход агента", "It's the agent's turn")}

        tile = _norm(tile)
        if tile not in self.player:
            return {"ok": False, "error": self._t("Такой кости нет на руке", "You don't have that tile")}

        if self.left is None:
            self.player.remove(tile)
            self._place_first(tile)
            self.moves += 1
            self.message = self._msg("Вы начали игру.", "You started the game.")
            self.turn = "agent"
            self._check_win()
            return {"ok": True}

        fits_left = self._fits_end(tile, self.left)
        fits_right = self._fits_end(tile, self.right)
        if not fits_left and not fits_right:
            return {"ok": False, "error": self._t("Кость не подходит ни к одному концу", "Tile doesn't fit either end")}

        if side not in ("left", "right"):
            side = "left" if fits_left else "right"

        if side == "left" and not fits_left:
            return {"ok": False, "error": self._t("Кость не подходит к левому концу", "Tile doesn't fit the left end")}
        if side == "right" and not fits_right:
            return {"ok": False, "error": self._t("Кость не подходит к правому концу", "Tile doesn't fit the right end")}

        self.player.remove(tile)
        if side == "left":
            self._place_left(tile)
        else:
            self._place_right(tile)
        self.moves += 1
        self.history.append({"who": "player", "tile": list(tile), "side": side})
        self.message = self._msg("Ваш ход принят.", "Move accepted.")
        self.turn = "agent"
        self._check_win()
        return {"ok": True}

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
        if self.left is None:
            return (self.agent[0], "left")
        moves = []
        for t in self.agent:
            if self._fits_end(t, self.left):
                moves.append((t, "left"))
            if self._fits_end(t, self.right):
                moves.append((t, "right"))
        if not moves:
            return None

        def score(m):
            t, side = m
            return (30 if t[0] == t[1] else 0) + tile_sum(t)

        moves.sort(key=score, reverse=True)
        return moves[0]

    def agent_legal_moves(self):
        """Список легальных ходов агента: [{'tile':[a,b],'side':'left'|'right'}]."""
        if self.left is None:
            return [{"tile": list(t), "side": "left"} for t in self.agent]
        out = []
        for t in self.agent:
            if self._fits_end(t, self.left):
                out.append({"tile": list(t), "side": "left"})
            if self._fits_end(t, self.right):
                out.append({"tile": list(t), "side": "right"})
        return out

    def apply_agent_move(self, tile, side="auto"):
        """Применить ход агента (используется и алгоритмом, и LLM)."""
        if self.winner:
            return {"ok": False, "error": self._t("Игра окончена", "Game over")}
        if self.turn != "agent":
            return {"ok": False, "error": self._t("Сейчас не ход агента", "It's not the agent's turn")}

        tile = _norm(tuple(tile))
        if tile not in self.agent:
            return {"ok": False, "error": self._t("Такой кости нет у агента", "The agent doesn't have that tile")}

        if self.left is None:
            self.agent.remove(tile)
            self._place_first(tile)
            self.moves += 1
            self.message = self._msg("Агент начал игру.", "The agent started the game.")
            self.turn = "player"
            self._check_win()
            return {"ok": True, "action": "play", "tile": list(tile), "side": "left"}

        fits_left = self._fits_end(tile, self.left)
        fits_right = self._fits_end(tile, self.right)
        if not fits_left and not fits_right:
            return {"ok": False, "error": self._t("Кость не подходит ни к одному концу", "Tile doesn't fit either end")}
        if side not in ("left", "right"):
            side = "left" if fits_left else "right"
        if side == "left" and not fits_left:
            return {"ok": False, "error": self._t("Кость не подходит к левому концу", "Tile doesn't fit the left end")}
        if side == "right" and not fits_right:
            return {"ok": False, "error": self._t("Кость не подходит к правому концу", "Tile doesn't fit the right end")}

        self.agent.remove(tile)
        if side == "left":
            self._place_left(tile)
            self.message = self._msg(f"Агент поставил {tile[0]}:{tile[1]} влево", f"The agent played {tile[0]}:{tile[1]} to the left")
        else:
            self._place_right(tile)
            self.message = self._msg(f"Агент поставил {tile[0]}:{tile[1]} вправо", f"The agent played {tile[0]}:{tile[1]} to the right")
        self.moves += 1
        self.history.append({"who": "agent", "tile": list(tile), "side": side})
        self.turn = "player"
        self._check_win()
        return {"ok": True, "action": "play", "tile": list(tile), "side": side}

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
            tile, side = choice
            return self.apply_agent_move(tile, side)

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
            actions.append({k: r[k] for k in ("action", "tile", "side") if k in r})
        return actions

    # ---------- состояние ----------

    def state(self, reveal=False):
        return {
            "player_hand": [list(t) for t in self.player],
            "agent_count": len(self.agent),
            "agent_hand": [list(t) for t in self.agent] if reveal else None,
            "chain": [list(t) for t in self.board],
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
