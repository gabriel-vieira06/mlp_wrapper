# Treinamento, exportação e avaliação MNIST

Cada notebook treina uma topologia em CPU, exporta os pesos e vieses para o
Vivado e avalia as 10.000 imagens dos dez lotes do repositório. Os mesmos
lotes são usados nos notebooks de validação PYNQ-Z1.

| Topologia | Camadas | Notebook no repositório | Google Colab |
| --- | --- | --- | --- |
| `64_32` | 784 → 64 → 32 → 10 | [Treinar 64_32](backup_mlp_train_and_export.ipynb) | [Abrir 64_32 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/topologies/Notebooks/backup_mlp_train_and_export.ipynb) |
| `256` | 784 → 256 → 10 | [Treinar 256](mlp_256_train_and_export.ipynb) | [Abrir 256 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/topologies/Notebooks/mlp_256_train_and_export.ipynb) |
| `256_128` | 784 → 256 → 128 → 10 | [Treinar 256_128](mlp_256_128_train_and_export.ipynb) | [Abrir 256_128 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/topologies/Notebooks/mlp_256_128_train_and_export.ipynb) |
| `500_500` | 784 → 500 → 500 → 10 | [Treinar 500_500](mlp_500_500_train_and_export.ipynb) | [Abrir 500_500 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/topologies/Notebooks/mlp_500_500_train_and_export.ipynb) |
| `512_256_128` | 784 → 512 → 256 → 128 → 10 | [Treinar 512_256_128](mlp_512_256_128_train_and_export.ipynb) | [Abrir 512_256_128 no Colab](https://colab.research.google.com/github/gabriel-vieira06/mlp_wrapper/blob/topologies/Notebooks/mlp_512_256_128_train_and_export.ipynb) |

## Executar no Google Colab

1. Abra o link do Colab na tabela, revise os parâmetros da topologia e
   execute todas as células.
2. A primeira célula de código usa os pacotes do ambiente padrão do Colab
   e procura um checkout com os módulos e lotes do projeto. Em um ambiente
   novo ela clona a branch pública `topologies` com histórico raso em
   `/content/mlp_wrapper`.
3. Os resultados ficam em `Notebooks/.local/runs/` dentro do checkout por
   padrão. Para baixar `mem/`, `metrics.json` e `predictions.csv` em um ZIP,
   defina `DOWNLOAD_RESULTS = True` nos parâmetros antes de executar tudo.
   Se a execução já terminou, defina o valor na célula final e execute-a
   para baixar os arquivos existentes.

Os arquivos do ambiente Colab são temporários. Para salvar diretamente no
Google Drive, monte-o pela aba **Arquivos** do Colab e escolha em `OUTPUT_DIR`
um caminho novo sob `/content/drive/MyDrive/`.

## Executar no Jupyter local

Abra o notebook da topologia no Jupyter com o ambiente Python do repositório.
Use a pasta `Notebooks/` do checkout para localizar `mlp_training.py`, revise
os parâmetros e execute todas as células.
[Configuração do ambiente](../README.md#python-environment)

## Parâmetros

O treino usa as imagens de treinamento do MNIST, com 15 épocas, lote de 64
imagens, taxa de aprendizado de `0.001` e semente `42`. `DATA_DIR` pode apontar
para um cache MNIST existente. Cada execução usa um novo diretório em
`Notebooks/.local/runs/` por padrão. Se escolher outro `OUTPUT_DIR`, use um
caminho que ainda não exista. Execute novamente a célula de parâmetros para
gerar outro nome de execução.

Para avaliar pesos já treinados, defina `EXISTING_MEMORIES` com o caminho dos
arquivos `mlp_<topologia>_H*.mem`. Esse modo avalia o modelo inteiro com os
pesos fornecidos. Para comparar com uma medição na placa, use os mesmos pesos e
vieses que entraram na síntese do bitstream implantado.

## Métricas e arquivos

O relatório mostra acurácia global e por lote, precisão, recall, F1 por
dígito, F1 macro e ponderado, e matrizes de confusão com os rótulos
verdadeiros nas linhas e as previsões nas colunas. Uma execução com treinamento
também mostra a concordância entre o modelo PyTorch em ponto flutuante e a
referência em ponto fixo. Ambos recebem os mesmos pixels dos lotes versionados.
A referência inteira usa as palavras exportadas, preservando o alinhamento
dos vieses e o truncamento no RTL. Para comparar com a placa, use as
métricas do modo `rtl` e compare os acertos para o mesmo ID de lote. A
latência e a vazão do FPGA são medidas pelo notebook executado na placa.
[Validação PYNQ-Z1](../PYNQ/notebooks/README.md)

- **`mem/`** reúne os pesos e vieses em 32 bits com os nomes esperados pelo
  Vivado. Passe este diretório após o diretório de saída no comando de criação
  do projeto. [Geração do projeto](../scripts/README.md#create-a-topology-project)
- **`metrics.json`** registra métricas e hashes para identificar os arquivos
  usados na execução.
- **`predictions.csv`** registra rótulo, previsões e os dez escores inteiros
  do RTL por imagem.

Por exemplo, gere um projeto `256_128` com as memórias de uma execução
usando um diretório de projeto novo e substituindo o caminho de `mem/`.

```sh
vivado -mode batch -source Vivado/topologies/256_128/create_project.tcl \
  -tclargs ../mlp_256_128_treinado /caminho/da/execucao/mem
```
