// Sequential circuit exercising TC native `counter` (auto-matched from q <= load ? val : q + 1),
// `register_word` (with enable & synchronous reset), and `register_bit`.
module counter_fsm (
    input        clk,
    input        rst,
    input        load_en,
    input  [7:0] load_val,
    input        acc_en,
    output reg [7:0] cnt,
    output reg [7:0] acc,
    output reg       parity
);
    initial begin
        cnt = 8'd0;
        acc = 8'd0;
        parity = 1'b0;
    end

    always @(posedge clk) begin
        if (rst) begin
            cnt <= 8'd0;
        end else if (load_en) begin
            cnt <= load_val;
        end else begin
            cnt <= cnt + 8'd1;
        end
    end

    always @(posedge clk) begin
        if (rst) begin
            acc <= 8'd0;
            parity <= 1'b0;
        end else if (acc_en) begin
            acc <= acc + cnt;
            parity <= parity ^ cnt[0];
        end
    end
endmodule
