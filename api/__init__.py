# -*- coding: utf-8 -*-
import os

# 需要在首次导入数值库之前设置，避免底层线程池与章节线程重复分配资源。
if "OMP_NUM_THREADS" not in os.environ:
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
