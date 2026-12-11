# 挖矿软件配置参数


### rtx5070ti

```
# example:
sudo ./pearly --device 0 pool \
  --url YOUR_POOL \
  --wallet YOUR_PEARL_ADDRESS \
  --worker rig0 \
  --lock-cclock 2295 \
  --lock-cclock-mode pinned \
  --core-offset 0 \
  --mem-clock 810 \
  --fan 50 \
  --vcore-target 775 \
  --fabric-clock-ratio 0.55 \
  --fabric-min-mv 650 \
  --dashboard on

# Run onezerominer
sudo ./onezerominer --algo pearlhash --pool stratum+tcp://127.0.0.1:3333 --wallet prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma --worker double5070ti --cclk 2550 \
  --coff 220 \
  --mclk 405 \
  --fan 50 \
  --pass x

# Run mhminer
sudo ./mhminer --mine --algo pearl --protocol v2  --pool stratum+tcp://127.0.0.1:3333 --wallet prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma --worker rtx3090 --cclk 2300 \
  --coff 500 \
  --mclk 405 \
  --pass x \
  --device all

# Run wildrig-multi
sudo ./wildrig-multi --mine --algo pearl --protocol v2  --url stratum+tcp://127.0.0.1:3333 --user prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma --worker rtx3090 --cclk 1700 \
  --coff 180 \
  --mclk 405 \
  --fan 50 \
  --pass x
```
