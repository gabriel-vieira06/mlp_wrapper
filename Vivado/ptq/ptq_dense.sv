`timescale 1ns/1ps
// One frame is INPUTS quantized codes. Each accepted output is one neuron.
// Read consecutive row-major products synchronously and retire one group/clock.
module ptq_dense #(
    parameter integer INPUTS=784, OUTPUTS=10, XB=8, WB=8, BB=32, YB=16,
    parameter integer PB=16, AB=48, LANES=1, SHIFT=0,
    parameter bit X_SIGNED=0, Y_SIGNED=1, RELU=0,
    parameter WEIGHT_FILE="weights.mem", BIAS_FILE="bias.mem"
)(
    input wire clk, rst_n,
    input wire [XB-1:0] x,
    input wire x_valid,
    output wire x_ready,
    output wire [YB-1:0] y,
    output wire y_valid, y_last,
    input wire y_ready
);
    localparam integer IW = INPUTS > 1 ? $clog2(INPUTS) : 1;
    localparam integer OW = OUTPUTS > 1 ? $clog2(OUTPUTS) : 1;
    localparam integer WW = $clog2(INPUTS*OUTPUTS);
    localparam integer N = LANES < INPUTS ? LANES : INPUTS;
    typedef enum logic [1:0] {RECEIVE, MAC, DRAIN, SEND} state_t;
    state_t state;
    logic [IW-1:0] feature;
    logic [OW-1:0] neuron;
    logic [WW-1:0] address;
    logic [XB-1:0] samples [0:INPUTS-1];
    logic signed [WB-1:0] weights [0:INPUTS*OUTPUTS-1];
    logic signed [BB-1:0] biases [0:OUTPUTS-1];
    initial begin
        $readmemh(WEIGHT_FILE, weights);
        $readmemh(BIAS_FILE, biases);
    end

    assign x_ready = rst_n && state == RECEIVE;
    assign y_valid = rst_n && state == SEND;
    assign y_last = y_valid && neuron == OUTPUTS-1;
    always_ff @(posedge clk)
        if (x_valid && x_ready) samples[feature] <= x;

    logic signed [PB-1:0] product [0:N-1];
    for (genvar lane=0; lane<N; lane++) begin : multiply
        logic [XB-1:0] sample;
        logic signed [WB-1:0] weight;
        logic enabled;
        always_ff @(posedge clk) begin
            if (state == MAC) begin
                enabled <= feature + lane < INPUTS;
                if (feature + lane < INPUTS) begin
                    sample <= samples[feature + lane];
                    weight <= weights[address + lane];
                end
            end
        end
        wire signed [XB:0] operand = {X_SIGNED && sample[XB-1], sample};
        assign product[lane] = enabled ? operand * weight : 0;
    end

    logic signed [AB-1:0] acc, group_sum;
    logic pending;
    always_comb begin
        group_sum = acc;
        for (integer lane=0; lane<N; lane++)
            group_sum = group_sum + product[lane];
    end
    wire signed [AB-1:0] biased = group_sum + biases[neuron];
    wire signed [AB-1:0] activated = RELU && biased < 0 ? 0 : biased;

    // Floor division plus a half/sticky test also rounds negative ties to even.
    localparam integer WIDE = (AB > YB ? AB : YB) + 2;
    wire signed [WIDE-1:0] scaled;
    if (SHIFT < -AB) begin
        assign scaled = 0;
    end else if (SHIFT < 0) begin
        localparam integer R = -SHIFT;
        wire signed [WIDE-1:0] floor_value = $signed(activated) >>> R;
        wire half_bit = activated[R-1];
        wire sticky;
        if (R == 1) assign sticky = 0;
        else assign sticky = |activated[R-2:0];
        assign scaled = floor_value + $signed({1'b0, half_bit && (sticky || floor_value[0])});
    end else begin
        // Clamp the shift distance: larger shifts saturate any nonzero code.
        localparam integer L = SHIFT > YB ? YB : SHIFT;
        wire signed [WIDE+L-1:0] shifted = $signed(activated) <<< L;
        wire signed [WIDE-1:0] pos_limit = {1'b0, {(WIDE-1){1'b1}}};
        wire signed [WIDE-1:0] neg_limit = {1'b1, {(WIDE-1){1'b0}}};
        assign scaled = shifted > pos_limit ? pos_limit :
                        shifted < neg_limit ? neg_limit : shifted;
    end
    localparam logic signed [WIDE-1:0] YMAX = ({{(WIDE-1){1'b0}},1'b1} << (YB-Y_SIGNED)) - 1;
    localparam logic signed [WIDE-1:0] YMIN = Y_SIGNED ? -YMAX : 0;
    logic [YB-1:0] result;
    assign y = result;

    always_ff @(posedge clk) begin
        if (!rst_n) begin
            state <= RECEIVE;
            feature <= 0;
            neuron <= 0;
            address <= 0;
            pending <= 0;
            acc <= 0;
        end else case (state)
            RECEIVE: if (x_valid && x_ready) begin
                if (feature == INPUTS-1) begin
                    feature <= 0;
                    state <= MAC;
                end else feature <= feature + 1'b1;
            end
            MAC: begin
                if (pending) acc <= group_sum;
                pending <= 1;
                if (feature + N >= INPUTS) begin
                    address <= address + (INPUTS - feature);
                    feature <= 0;
                    state <= DRAIN;
                end else begin
                    address <= address + N;
                    feature <= feature + N;
                end
            end
            DRAIN: begin
                result <= scaled > YMAX ? YMAX : scaled < YMIN ? YMIN : scaled;
                pending <= 0;
                acc <= 0;
                state <= SEND;
            end
            SEND: if (y_ready) begin
                if (neuron == OUTPUTS-1) begin
                    address <= 0;
                    neuron <= 0;
                    state <= RECEIVE;
                end else begin
                    neuron <= neuron + 1'b1;
                    state <= MAC;
                end
            end
        endcase
    end
endmodule
