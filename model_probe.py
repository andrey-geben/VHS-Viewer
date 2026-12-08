#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Изолированная проверка .pt-модели.

Запускается отдельным процессом с лимитами памяти/времени со стороны Viewer.
Печатает одну JSON-строку в stdout; никаких других выводов.
"""
from __future__ import print_function

import json
import sys


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else ""
    result = {"ok": False, "error": "модель не проверена"}
    try:
        from ultralytics import YOLO

        model = YOLO(path)
        names = getattr(model, "names", None) or {}
        if not names:
            result = {"ok": False, "error": "модель не содержит классов — вероятно, файл повреждён"}
        else:
            result = {
                "ok": True,
                "classes": len(names),
                "task": str(getattr(model, "task", "") or "detect"),
            }
    except MemoryError:
        result = {"ok": False, "error": "проверка модели превысила лимит памяти"}
    except Exception as exc:
        result = {"ok": False, "error": "модель не прошла проверку: %s" % str(exc)[:300]}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
