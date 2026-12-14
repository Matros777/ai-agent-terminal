#!/usr/bin/env python3
"""
cli.py — терминальный интерфейс агента.

Запуск:
  python3 cli.py                 # интерактивный чат
  python3 cli.py "задача"        # выполнить одну задачу и выйти
"""

import sys

from agent import run_agent
from real_tools import TOOLS


def print_banner():
    print("=" * 60)
    print("🤖 AI AGENT — CLI")
    print("=" * 60)
    print(f"Инструментов: {len(TOOLS)}: {', '.join(TOOLS)}")
    print("Команды: /tools — список, /quit — выход")
    print("=" * 60)


def main():
    # Одна задача из аргумента
    if len(sys.argv) > 1:
        task = " ".join(sys.argv[1:])
        print(f"📋 Задача: {task}\n")
        result = run_agent(task)
        print("\n" + "=" * 60)
        print("🤖 ОТВЕТ:")
        print(result["final"])
        return

    # Интерактивный режим
    print_banner()
    while True:
        try:
            user = input("\n🧑 Вы > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n👋 Пока!")
            break

        if not user:
            continue
        if user in ("/quit", "/exit", "exit", "quit"):
            print("👋 Пока!")
            break
        if user == "/tools":
            for name, spec in TOOLS.items():
                print(f"  {name:12} — {spec['description']}")
            continue

        print("🤖 Агент думает...")
        try:
            result = run_agent(user)
        except Exception as e:
            print(f"❌ Ошибка: {e}")
            continue

        if result["steps"]:
            print(f"   (выполнено шагов: {len(result['steps'])})")
        print(f"🤖 Агент > {result['final']}")


if __name__ == "__main__":
    main()
