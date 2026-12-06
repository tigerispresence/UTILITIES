-- Round 4 (F11, F12): a missing package is named and counted; the unknown function f_w(b) takes the width of
-- the other operand (4); generate index i is a per-copy constant (0 in g[0], 1 in g[1]).
library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
use work.missing_pkg.all;
entity r4_pkg is port (clk : in std_logic; idx : in unsigned(0 downto 0); a, b : in unsigned(3 downto 0);
  sel : out std_logic_vector(1 downto 0); y : out unsigned(3 downto 0)); end;
architecture rtl of r4_pkg is begin
  g : for i in 0 to 1 generate
    process (clk) begin if rising_edge(clk) then
      if idx = i then sel(i) <= '1'; else sel(i) <= '0'; end if;
    end if; end process;
  end generate;
  process (clk) begin if rising_edge(clk) then y <= a - f_w(b); end if; end process;
end;
