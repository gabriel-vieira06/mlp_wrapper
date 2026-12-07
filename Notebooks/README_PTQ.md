# Estudo de quantização pós-treinamento das MLPs

Os cinco notebooks comparam a acurácia de redes MNIST quantizadas com a
referência Float32 e estimam os custos de armazenamento e aritmética para a
PYNQ-Z1. As dimensões vêm de
[`topologies.json`](../Vivado/topologies/topologies.json).

| Topologia | Notebook |
| --- | --- |
| 784 → 64 → 32 → 10 | [mlp_64_32_ptq.ipynb](mlp_64_32_ptq.ipynb) |
| 784 → 256 → 10 | [mlp_256_ptq.ipynb](mlp_256_ptq.ipynb) |
| 784 → 256 → 128 → 10 | [mlp_256_128_ptq.ipynb](mlp_256_128_ptq.ipynb) |
| 784 → 500 → 500 → 10 | [mlp_500_500_ptq.ipynb](mlp_500_500_ptq.ipynb) |
| 784 → 512 → 256 → 128 → 10 | [mlp_512_256_128_ptq.ipynb](mlp_512_256_128_ptq.ipynb) |

O código Python compartilhado prepara referências e amostras de calibração,
executa a simulação inteira, calcula métricas e estimativas e grava os
artefatos. O estudo mantém a arquitetura e os hiperparâmetros de
`mlp_training.py` com um laço de treino adaptado à divisão estratificada.
A avaliação E1/E2 reaproveita `rtl_logits` de `mlp_fixed_point.py`.
[`mlp_quantization_experiment.py`](mlp_quantization_experiment.py) ·
[`mlp_training.py`](mlp_training.py) · [`mlp_fixed_point.py`](mlp_fixed_point.py)

## Execução

Use Python 3.12 e execute os comandos abaixo a partir da raiz do checkout.
[Ambiente Python do repositório](../README.md#python-environment)

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt
python -m jupyterlab
```

Abra o notebook correspondente à topologia, revise a célula de configuração e
execute as células em ordem. A primeira execução baixa os dados oficiais do
MNIST pelo TorchVision. É possível apontar para um cache existente.
O treino padrão usa 15 épocas, taxa de aprendizado de 0,001, lotes de 64 e
semente 42. Os notebooks gravam a referência Float32 antes da calibração e
reutilizam seus pesos e vieses em toda a matriz experimental. Use
`MODEL_MODE="load"` e informe `CHECKPOINT_PATH` para carregar um
`state_dict` Float32 da topologia. O fluxo verifica os metadados de
divisão dos checkpoints gerados pelo estudo.

No Google Colab, disponibilize um checkout que já contenha os arquivos PTQ
em `/content/mlp_wrapper` ou indique seu caminho na variável de ambiente
`MLP_REPO_ROOT`. Abra o notebook correspondente e use os pacotes
preinstalados se PyTorch, TorchVision, NumPy, pandas, scikit-learn e
Matplotlib estiverem disponíveis em versões compatíveis. Para persistir a
execução, configure `OUTPUT_DIR` em um Drive montado ou baixe a pasta de
resultados antes do encerramento da sessão.

| Parâmetro | Efeito |
| --- | --- |
| `DATA_DIR`, `DOWNLOAD_MNIST` | Cache dos dados e permissão de baixar o dataset |
| `OUTPUT_DIR` | Diretório base para novas execuções |
| `SEED`, `EPOCHS`, `LEARNING_RATE`, `BATCH_SIZE`, `DEVICE` | Divisão, inicialização, treino e dispositivo PyTorch |
| `matrix` | Lista das configurações integrais a comparar |
| `RUN_SENSITIVITY`, `sensitivity` | Habilitação dos estudos isolados e valores a investigar |
| `RUN_ACC32` | Habilitação das variantes integrais com acumulador de 32 bits |
| `MAX_ACCURACY_DROP_PP`, `TIE_BREAK` | Tolerância em pontos percentuais e ordem de desempate na validação |

Para precisão mista, informe tuplas em `QuantizationSpec` com uma
largura por camada aplicável para pesos, vieses, ativações ocultas ou
acumuladores. Os expoentes seguem a mesma convenção. Por exemplo, em
`64_32` use três valores para os pesos e dois para as ativações ocultas.
Use `None` para calibração automática de expoentes e de larguras de bias.
`n_mult` permite estudar os grupos de acumulação e as leituras da memória.
`observe_partials` força o registro dos extremos intermediários ao custo
de um caminho de inferência mais lento.

## Protocolo de dados

| Subconjunto | Exemplos | Uso |
| --- | ---: | --- |
| Treino | 50.000 | Ajuste do modelo Float32 |
| Calibração | 5.000 | Distribuições e escalas |
| Validação | 5.000 | Comparação, Pareto e seleção |
| Teste oficial | 10.000 | Avaliação final, na ordem original |

As três partições iniciais são estratificadas por classe e derivadas dos
60.000 exemplos oficiais de treino. Use a mesma semente de divisão em todas
as topologias. A execução salva os índices, o que permite recuperar a
partição mesmo se o algoritmo de divisão mudar. Os notebooks
[anteriores](README.md) treinavam com os 60.000 exemplos e usavam os dez
lotes versionados para avaliação. No fluxo PTQ a validação determina as
recomendações e o teste oficial só é avaliado após a seleção.
Checkpoints externos sem índices verificáveis são identificados na
execução. Para comparar topologias com a separação proposta, confirme
a origem do checkpoint e o pré-processamento usado no treino.

Cada rede tem camadas densas, ReLU nas ocultas e dez logits lineares.
O treino usa entropia cruzada e o argmax dos logits determina a classe.
Todas as configurações são pós-treinamento, com o checkpoint Float32
mantido como referência ao longo da execução.

## Formatos e experimentos

Um inteiro armazenado \(q\) representa \(q\,2^{-F}\), onde \(F\) é o
expoente fracionário registrado. A largura nominal é o número de bits
armazenados. A largura efetiva das palavras com sinal mede o menor
comprimento que preserva os mesmos códigos em complemento de dois.
Os dois formatos de referência usados nas estatísticas têm 32 bits
nominais. A resolução é \(2^{-F}\). A faixa dinâmica é o intervalo
entre os códigos mínimo e máximo multiplicados pela resolução.
O erro de quantização compara os valores reconstruídos com os dados
Float32. Remover bits redundantes de sinal preserva \(F\) e a resolução.

Por padrão, o maior módulo observado determina \(F\) separadamente em
cada camada. Um percentil opcional permite reduzir a faixa para ganhar
resolução e contabilizar quantos códigos atingem a saturação. `F < 0`
indica passos maiores que uma unidade. Pesos e ativações quantizadas
com sinal usam os limites simétricos \([-2^{B-1}+1, 2^{B-1}-1]\).
As saídas ReLU podem usar formato sem sinal quando essa opção for
ativada. Vieses usam complemento de dois e escala \(F_x+F_w\).
Sua largura pode ser escolhida por camada, dentro do limite de
48 bits, ou calculada a partir dos inteiros obtidos.

As entradas partem dos bytes originais. A referência divide o pixel por
255 em Float32. No PTQ integral, uma tabela calcula os códigos a partir
da razão exata `pixel / 255` ou `pixel / 256`. O byte 255 representa
1 no primeiro caso e 255/256 no segundo antes da quantização. Com
expoentes fracionários altos, o arredondamento anterior a Float32
pode alterar o último bit do código obtido pela razão exata. Os experimentos
incluem entradas de 8 e 16 bits, com e sem sinal. A largura da interface
AXI é uma decisão separada.

| Grupo | Operações avaliadas |
| --- | --- |
| E0 | Referência Float32 |
| E1 | Q10.22 de 32 bits conforme as convenções do RTL legado |
| E2 | Pesos e vieses Q4.28, pixels, ativações e logits Q10.22, conforme o modelo misto do RTL |
| E3–E9 | PTQ integral com larguras de peso/ativação 16/16, 12/16, 8/16, 8/12, 8/8, 6/8 e 4/8, inicialmente com acumulador de 48 bits |
| `E7_bias32` | Vieses alinhados armazenados em 32 bits, mantendo as escalas de E7 |
| Acumuladores reduzidos | Experimentos de 32 bits quando o limite conservador calculado para os pesos armazenados cabe nessa largura |
| Sensibilidade dos pesos | Pesos quantizados e reconstruídos, com vieses e operadores Float32 |
| Sensibilidade das ativações | Entradas e ativações quantizadas e reconstruídas, com operadores e parâmetros Float32 |
| Sensibilidade da normalização | Inferência Float32 com entrada dividida por 256 para isolar o efeito da razão |

E1 usa a palavra de bias sem extensão de sinal antes do deslocamento de
10 bits. E2 estende o sinal do bias e desloca 22 bits para a escala
do produto. Os dois modelos de referência usam acumulação modular de
64 bits e retornam fatias de 32 bits dos resultados após deslocamento
aritmético, com wrap em caso de estouro. Uma tabela de 256 códigos
converte o pixel normalizado em Float32 para Q10.22 e replica a
convenção dos lotes versionados. E1 e E2 são referências para a
comparação na validação. A função `rtl_logits` reproduz a aritmética.
[`mlp_fixed_point.py`](mlp_fixed_point.py)
Os estudos de sensibilidade aplicam *fake quantization* para isolar
diferentes fontes de erro. O caminho PTQ integral utiliza códigos
inteiros em multiplicações, somas, adição de bias, ReLU e reescala.
A reescala usa deslocamentos, arredondamento ao mais próximo com
empates para o par e saturação após o arredondamento.
O experimento distingue overflow de produto, soma parcial e adição
de bias, e contabiliza separadamente a saturação das saídas.

## Seleção e leitura das estimativas

O limite `MAX_ACCURACY_DROP_PP` representa a perda em pontos percentuais
aceita em relação a E0 na validação. Por padrão, com 0,5 pp e E0 em 98,0%,
o limite seria 97,5%. A fronteira de Pareto considera as configurações
válidas segundo acurácia, bits de pesos, bits de ativações ocultas,
maior largura de operando e proxy aritmético. As recomendações exigem
a tolerância e ausência de condições numéricas inválidas. Entre as
opções elegíveis na fronteira, o compromisso minimiza a distância ao
ponto ideal, com cada objetivo normalizado entre seus extremos.
Os papéis de maior acurácia e menor armazenamento total são resolvidos
separadamente. Os desempates usam os campos configurados, com o ID como
último critério.

Os bits totais de armazenamento somam pesos, vieses, uma imagem de
entrada, ativações ocultas e logits. O mínimo teórico de BRAM36 para
pesos é o total de bits dividido por 36.864, arredondado para cima.
A projeção geométrica usa ROMs independentes por camada, com grupos
contíguos em uma palavra de leitura e padding no fim dos grupos de
neurônios. A alternativa por replicação considera cópias estreitas
com até duas portas de leitura independentes cada. Quando a entrada é
serial, o modelo inclui o custo geométrico do buffer de entrada.
As ativações ocultas e logits aparecem separadamente em bits.

A sinalização de compatibilidade teórica com a PYNQ-Z1 compara a
projeção geométrica total com 140 BRAM36 e uma alocação de `N_MULT`
multiplicadores por camada com 220 DSP48E1. O teste dimensional verifica
as duas orientações dos operandos nos limites de 25 × 18 bits e um
acumulador de até 48 bits. Como o multiplicador opera com sinal, um operando
sem sinal recebe um zero à esquerda. O indicador de faixa do acumulador
usa separadamente os extremos analíticos obtidos dos pesos efetivamente
armazenados e da faixa permitida para as entradas. O limite de tipo mais
conservador leva em conta a expressão \(B_x+B_w+\lceil\log_2 n\rceil\)
e a faixa do bias.

O proxy aritmético soma, em cada MAC, o produto das larguras dos
operandos e a largura do acumulador, incluindo o custo de uma soma
de bias por saída. Suas unidades são apenas para comparação entre
configurações. O empacotamento real, o paralelismo, os recursos
usados pela infraestrutura AXI, a frequência e a utilização física
exigem avaliação na síntese e implementação.

## Saídas e integração em SystemVerilog

Cada execução usa um diretório próprio sob
`Notebooks/.local/ptq_runs/<topologia>/<id>/` por padrão. Os relatórios
de calibração e validação permitem relacionar as escolhas de largura
às distribuições, aos erros e aos custos. A avaliação final registra as
predições na ordem oficial do MNIST, as métricas de classificação e
as matrizes de confusão. A ordem dos índices segue a numeração dos dez
lotes existentes. No modo legado, foi verificada a correspondência
entre os códigos de pixel e rótulos do conjunto oficial e os dez lotes
versionados para Vivado.

- `float_model.pt`, `experiment_config.json` e `dataset_split.json`
  registram o modelo de referência, o ambiente, os parâmetros da
  execução e os índices utilizados.
- `training_history.csv` registra época, perda média e acurácia de treino,
  quando disponíveis.
- `parameter_statistics.csv`, `activation_statistics.csv` e
  `layer_formats.csv` registram a caracterização e os formatos.
- `validation_sweep.csv`, `validation_metrics.json`,
  `pareto_front.csv` e `selection.json` registram a comparação e a seleção.
- `test_summary.csv`, `test_metrics.json`, `predictions.csv` e `figures/` reúnem os
  resultados de teste e visualizações.
- `selected_configurations/<id>/` reúne `quantization.json`,
  `quantized_reference.npz` e `mem/` para as configurações exportadas.
  O manifesto `sha256.json` permite verificar a integridade dos arquivos.

Cada peso ocupa uma linha hexadecimal em ordem `(saídas, entradas)`,
com todos os pesos de um neurônio antes do próximo. Cada bias segue a
ordem dos neurônios. As palavras usam a largura declarada
e complemento de dois para formatos com sinal. Bits de preenchimento
até o dígito hexadecimal são zero. Para estender sinal, use a largura
registrada, inclusive quando ela não for múltipla de quatro. Os logits
inteiros em `quantized_reference.npz` seguem os mesmos índices de teste
das previsões e permitem comparar o testbench bit a bit.

As memórias PTQ exigem um datapath SystemVerilog com larguras por
camada, vieses já alinhados, extensão de sinal, política de overflow
e reescala implementadas de acordo com `quantization.json`. Os
adaptadores existentes esperam palavras de 32 bits e as convenções
E1/E2. Na integração, será necessário definir o tratamento dos bytes
de entrada na fronteira AXI, validar a ordem de acumulação e o
endereçamento para `N_MULT`, adaptar ReLU e logits, e comparar os
códigos exportados no testbench antes de avaliar recursos e acurácia
na placa. A ROM de pesos atual lê endereços consecutivos de forma
síncrona. A ROM de vieses lê de forma combinacional e replica a mesma
palavra quando há várias pistas. Se a integração processar vários
neurônios simultaneamente, revise como cada pista recebe seu próprio
bias antes de comparar os logits.
[`mlp_topology.sv`](../Vivado/topologies/common/mlp_topology.sv)

## Testes sem treino completo

Execute o comando abaixo a partir da raiz do checkout.

```sh
python -m unittest discover -s tests -p 'test_mlp_ptq_*.py'
```

Os casos sintéticos verificam a aritmética, o alinhamento, a
separação dos dados, a seleção e a leitura dos artefatos sem exigir
download do MNIST. Os testes de fumaça usam exemplos reduzidos para
verificar o fluxo das cinco topologias.
