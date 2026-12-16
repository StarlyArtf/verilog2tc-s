module state_pack(input clk, en, stall, input [7:0] a, b,
                  output [15:0] pair, output reg [3:0] count = 0);
  reg [7:0] lo = 0, hi = 0;
  always @(posedge clk) begin
    if (en) begin
      lo <= a;
      hi <= b;
    end
    if (!stall) count <= count + 1'b1;
  end
  assign pair = {hi, lo};
endmodule
