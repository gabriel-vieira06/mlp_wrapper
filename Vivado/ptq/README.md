# Projetos Vivado de quantização pós-treinamento

Cada pasta `<topologia>/<configuração>/` contém o script `create_project.tcl`,
os pesos e vieses treinados em `mem/`, os formatos por camada em
`quantization.json` e dois quadros de referência em `sim/`.
O campo `reference_split` identifica a partição usada para os vetores.

| Topologia | Configurações disponíveis no checkout |
| --- | --- |
| `64_32` | E3, E4, E5, E6, E7, E8, E9, E7_div256, E7_input16, E7_bias32, E7_div256_acc32, E8_acc32 |
| `256` | E8_acc32 |
| `256_128` | E8_acc32, E9_acc32 |
| `500_500` | E6_acc32, E8_acc32, E9_acc32 |
| `512_256_128` | E7_input16_acc32, E8_acc32, E9_acc32 |

## Criar e simular

A partir da raiz do repositório, com Vivado 2022.2, suporte ao Zynq-7000 e
Python 3 no PATH, execute o script do conjunto desejado. Use uma pasta de
saída vazia ou nova para cada projeto.

```sh
vivado -mode batch -source Vivado/ptq/64_32/E8_acc32/create_project.tcl \
  -tclargs ../vivado_64_32_E8_acc32
```

Abra `../vivado_64_32_E8_acc32/mlp_ptq.xpr` e use **Run Behavioral Simulation**.
Por padrão, o testbench classifica as 1.000 imagens do lote 00 do MNIST oficial.
Para escolher outro lote, feche a simulação, ajuste os parâmetros na console
Tcl do Vivado e relance-a. O exemplo avalia os índices 3000 a 3999.

```tcl
set_property generic {BATCH_ID=3 NUM_TESTS=1000} [get_filesets sim_1]
launch_simulation
```

Os lotes vão de 0 a 9. `NUM_TESTS` aceita de 1 a 1000 e seleciona as primeiras
imagens daquele lote. O lançamento já executa o teste até o fim. Para atualizar
um projeto PTQ criado anteriormente, abra-o com a simulação fechada e execute
`source /caminho/do/mlp_wrapper/scripts/configure_ptq_batch_simulation.tcl`.
O script configura o lote 00 e registra os dez pares de arquivos em `sim_1`.

O driver recupera o byte original de cada palavra Q10.22 do lote e consulta
uma tabela de 256 códigos calculada com a normalização, o expoente e os limites
da configuração PTQ. Cada imagem ocupa 784 transferências de entrada e dez de
saída. A classe prevista é o índice do maior logit com sinal, com preferência
pelo primeiro índice em empates. **Run Synthesis** usa o top
`mlp_design_wrapper`, com PS, DMA e FCLK0 de 50 MHz.

### Resultados e comparação

O XSim exibe a acurácia, a matriz de confusão (linhas reais, colunas preditas),
a precisão, o recall, o F1 e o suporte de cada dígito, além do F1 macro e
ponderado. Classes com denominador zero recebem valor zero, como no notebook.
Dois arquivos em `mlp_ptq.sim/sim_1/behav/xsim/` identificam a topologia, a
configuração e o lote no nome. Uma nova simulação do mesmo lote substitui
esses arquivos.

- `*_predictions.csv` registra índice oficial, lote, rótulo, classe prevista,
  latência em ciclos e os dez logits inteiros de cada imagem.
- `*_metrics.json` registra as métricas de classificação (acurácia e F1 em
  escala de 0 a 1), o clock e o desempenho simulado. A latência conta os ciclos
  desde a aceitação do primeiro pixel até a aceitação do último logit,
  inclusive. A vazão usa o intervalo da primeira entrada até a última saída
  do lote, incluindo as pausas entre imagens. O testbench envia uma imagem
  por vez a 50 MHz.

Para conferir o resultado contra a execução do notebook que gerou os mesmos
pesos, use o ambiente Python do repositório e informe o JSON da simulação e
a pasta da execução que contém `predictions.csv`.

```sh
python scripts/compare_ptq_batch.py \
  ../vivado_64_32_E8_acc32/mlp_ptq.sim/sim_1/behav/xsim/ptq_64_32_E8_acc32_batch_00_metrics.json \
  /caminho/da/execucao_do_notebook
```

A comparação alinha índices e rótulos, conta divergências de classe e de
logits com a referência PTQ, confere as métricas e calcula concordância e
queda de acurácia em pontos percentuais frente a Float32. O notebook exporta
predições de teste para as configurações selecionadas. Para as demais,
o RTL ainda produz os relatórios completos do lote.

Na PYNQ, use a mesma configuração, os mesmos índices e a mesma quantização de
entrada para comparar classes e logits. A latência medida pelos notebooks de
placa também inclui submissão do DMA, transferências e sincronização de cache.

O teste curto de dois quadros continua disponível para projetos com os vetores
`sim/`. Com a simulação fechada, selecione o top `ptq_tb` e limpe os genéricos
do lote (`set_property generic {} [get_filesets sim_1]`). Para voltar ao
lote, selecione o top `mlp_variant_tb`.

## Usar uma exportação dos notebooks

Use o mesmo gerador para qualquer configuração inteira exportada, inclusive
de precisão mista. Passe a pasta que contém `quantization.json` e `mem/`.

```sh
vivado -mode batch -source scripts/create_ptq_project.tcl \
  -tclargs /caminho/da/execucao/validation_configurations/E3 ../vivado_E3
```

O gerador confere as dimensões, larguras, contagens e preenchimento
hexadecimal. Em seguida copia as fontes e as memórias para `ptq_sources/`
no projeto. As novas exportações incluem vetores de simulação em `sim/`.
Para exportações antigas com vetores apenas em `quantized_reference.npz`,
defina `PTQ_PYTHON` com o caminho do interpretador Python com NumPy instalado.
Com apenas o manifesto e as memórias, o gerador prepara a síntese e a
simulação dos lotes versionados.

Os notebooks também gravam as referências E1 e E2 em
`legacy_configurations/<id>/mem/`. Para esses formatos, o gerador de
32 bits lê o marcador `weight_format.txt` e usa a aritmética do RTL legado.

```sh
vivado -mode batch -source Vivado/topologies/64_32/create_project.tcl \
  -tclargs ../vivado_64_32_E2 /caminho/da/execucao/legacy_configurations/E2/mem
```

E0 e os ensaios que isolam a sensibilidade de pesos ou ativações usam
operações Float32 como referência do estudo.

## Contrato do DMA e aritmética

Envie 784 palavras AXI de 32 bits por imagem, uma por pixel, na ordem do
MNIST. Cada palavra contém o **código de entrada quantizado** nos bits
menos significativos. Para obter os códigos a partir dos bytes originais,
use `quantize_pixels` com `input_bits`, `input_frac_bits`, `input_signed`
e `input_mode` do manifesto. A aplicação faz a normalização e a quantização
uma única vez. O RTL conta as 784 transferências aceitas. A saída contém dez
logits com extensão de sinal para 32 bits, com `TLAST` na décima transferência.
A classe é o índice do maior logit interpretado como inteiro com sinal.
Os buffers Q10.22 dos notebooks de placa legados usam outra escala.

Cada camada lê pesos em ordem de neurônio e depois de entrada, acumula grupos
de até `n_mult` produtos consecutivos de um neurônio e soma o bias na escala
do produto. As ocultas aplicam ReLU antes da reescala. O RTL arredonda para
o par mais próximo em empates e satura aos limites declarados da saída.
A equivalência com a referência inteira vale quando produtos e acumuladores
cabem nas larguras declaradas. O gerador rejeita exportações marcadas como
diagnósticas por overflow. [Aritmética de referência](../../Notebooks/mlp_integer_inference.py)
